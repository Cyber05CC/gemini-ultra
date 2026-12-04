# -*- coding: utf-8 -*-
"""
Minimalist Monochrome Desktop UI for Google AI Ultra 3-Step Injector.
Typography: Space Grotesk | Palette: Black & White | Author: arslon.ai | Telegram: @darken_ai
"""
from __future__ import annotations

import datetime
import queue
import sys
import threading
import time
import webbrowser
from pathlib import Path

from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QFontDatabase, QIcon, QPainter, QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from device_bridge import (
    BUNDLE_DIR,
    HERE,
    AdbClient,
    FridaSession,
    ensure_root,
    get_device_info,
    set_log_callback,
)
from plan_a_core import (
    BASE_SKU_CHOICES,
    DEFAULT_ALIAS,
    DEFAULT_BASE_SKU,
    GMAIL_SKU,
    STAGE_ADD_BASE,
    STAGE_ADD_GMAIL,
    STAGE_ADD_ULTRA,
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
    products_for_query,
    resolve_base_sku,
    sanitize_alias,
    select_stage_purchase,
    select_strip_purchase,
    summarize_offers,
    validate_stage_state,
)
from updater import check_and_apply_update, read_local_build_info

THEMES = {
    "dark": {
        "bg": "#09090B",
        "surface": "#111114",
        "surface_alt": "#18181C",
        "border": "#242429",
        "border_strong": "#3F3F46",
        "text": "#FAFAFA",
        "text_muted": "#A1A1AA",
        "text_dim": "#71717A",
        "accent_bg": "#FFFFFF",
        "accent_fg": "#09090B",
        "accent_hover": "#E4E4E7",
        "btn_bg": "#18181B",
        "btn_hover": "#27272A",
        "pill_ok_bg": "#FFFFFF",
        "pill_ok_fg": "#09090B",
        "pill_idle_bg": "#18181B",
        "pill_idle_fg": "#D4D4D8",
        "log_bg": "#0C0C0E",
    },
    "light": {
        "bg": "#FAFAFA",
        "surface": "#FFFFFF",
        "surface_alt": "#F4F4F5",
        "border": "#E4E4E7",
        "border_strong": "#D4D4D8",
        "text": "#09090B",
        "text_muted": "#52525B",
        "text_dim": "#71717A",
        "accent_bg": "#09090B",
        "accent_fg": "#FFFFFF",
        "accent_hover": "#27272A",
        "btn_bg": "#F4F4F5",
        "btn_hover": "#E4E4E7",
        "pill_ok_bg": "#09090B",
        "pill_ok_fg": "#FFFFFF",
        "pill_idle_bg": "#F4F4F5",
        "pill_idle_fg": "#27272A",
        "log_bg": "#F4F4F5",
    },
}


def load_space_grotesk_family() -> str:
    font_dirs = [BUNDLE_DIR / "fonts", HERE / "fonts"]
    loaded_family = ""
    for fdir in font_dirs:
        if not fdir.is_dir():
            continue
        for ttf in sorted(fdir.glob("SpaceGrotesk-*.ttf")):
            fid = QFontDatabase.addApplicationFont(str(ttf))
            if fid != -1 and not loaded_family:
                fams = QFontDatabase.applicationFontFamilies(fid)
                if fams:
                    loaded_family = fams[0]
    return loaded_family or "Space Grotesk"


def make_app_icon() -> QIcon:
    pix = QPixmap(64, 64)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setBrush(QColor("#09090B"))
    p.setPen(QColor("#FFFFFF"))
    p.drawRoundedRect(2, 2, 60, 60, 14, 14)
    p.setPen(QColor("#FFFFFF"))
    font = QFont("Space Grotesk", 26, QFont.Weight.Bold)
    p.setFont(font)
    p.drawText(pix.rect(), Qt.AlignmentFlag.AlignCenter, "G1")
    p.end()
    return QIcon(pix)


def get_ui_states_dir() -> Path:
    import os
    import tempfile
    candidates = [HERE / "states"]
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            candidates.append(Path(local_app) / "GeminiUltra" / "states")
    candidates.append(Path(tempfile.gettempdir()) / "GeminiUltra" / "states")
    for c in candidates:
        try:
            c.mkdir(parents=True, exist_ok=True)
            probe = c / ".w.tmp"
            probe.write_bytes(b"1")
            probe.unlink(missing_ok=True)
            return c
        except OSError:
            continue
    return Path(tempfile.gettempdir())


class BackendWorker(QObject):
    """Runs all ADB, Frida, and Play library.db operations sequentially off the UI thread."""

    sig_log = pyqtSignal(str, str)
    sig_snapshot = pyqtSignal(dict)
    sig_busy = pyqtSignal(bool, str)
    sig_watch = pyqtSignal(bool, str, str)  # active, stage, hint
    sig_toast = pyqtSignal(bool, str)       # ok, message
    sig_restarting = pyqtSignal(str)

    def __init__(self, states_dir: Path):
        super().__init__()
        self.states_dir = states_dir
        self._queue: queue.Queue = queue.Queue()
        self._stop_all = threading.Event()
        self._cancel_watch = threading.Event()
        self._force_check = threading.Event()
        self.adb: AdbClient | None = None
        self.sess: FridaSession | None = None
        self.dev_info: dict = {}
        self.alias: str = DEFAULT_ALIAS
        self.base_sku: str = DEFAULT_BASE_SKU
        self.store: StateStore | None = None
        self.connected: bool = False

    def enqueue(self, action: str, payload: dict | None = None):
        self._queue.put((action, payload or {}))

    def request_cancel_watch(self):
        self._cancel_watch.set()

    def request_force_check(self):
        self._force_check.set()

    def shutdown(self):
        self._cancel_watch.set()
        self._stop_all.set()
        self._queue.put(("__quit__", {}))

    def _log(self, level: str, msg: str):
        self.sig_log.emit(level, msg)

    def run_loop(self):
        set_log_callback(self._log)
        try:
            while not self._stop_all.is_set():
                try:
                    action, payload = self._queue.get(timeout=0.3)
                except queue.Empty:
                    continue
                if action == "__quit__":
                    break
                self._dispatch(action, payload)
        finally:
            set_log_callback(None)
            if self.sess:
                try:
                    self.sess.close(stop_server=True)
                except Exception:
                    pass

    def _emit_snapshot(self, offers: list[dict], sync_res: dict):
        live = sync_res["live"]
        self.sig_snapshot.emit({
            "connected": self.connected,
            "serial": self.adb.serial if self.adb else "",
            "dev_info": dict(self.dev_info),
            "alias": self.alias,
            "base_sku": self.base_sku,
            "live": live,
            "offers_summary": summarize_offers(offers),
            "frida_ver": self.sess.frida_ver if self.sess else "",
            "g1_pid": self.sess.g1_pid if self.sess else 0,
        })

    def _refresh_sync(self, requery_offers: bool = True):
        if not self.sess or not self.store:
            return None
        if requery_offers or not self.sess._cached_offers:
            offers = self.sess.query_offers(products_for_query(STAGE_INSPECT, self.base_sku))
        else:
            offers = self.sess._cached_offers
        purchases = self.sess.read_purchases()
        sync_res = self.store.sync_from_live(purchases, offers, preferred_base=self.base_sku)
        live = sync_res["live"]
        if live["stage"] in (STAGE_INITIAL, STAGE_ADD_ULTRA, "base-only", "complete"):
            self.base_sku = live["base_sku"]
        if live["stage"] not in ("clean", "complete", "other") and not live.get("auto_renewing", True):
            self._log(
                "warn",
                "Subscription is cancelled (auto-renew OFF). Open Play Subscriptions -> Resubscribe, then click Refresh.",
            )
        self._emit_snapshot(offers, sync_res)
        return sync_res

    def _dispatch(self, action: str, payload: dict):
        try:
            if action == "connect":
                if payload.get("check_update") and "--no-update" not in sys.argv:
                    self._check_update_before_connect()
                    if self._stop_all.is_set():
                        return
                self._do_connect(restart_g1=bool(payload.get("restart_g1", False)))
            elif action == "refresh":
                if not self.connected:
                    self._do_connect(restart_g1=False)
                else:
                    self.sig_busy.emit(True, "Refreshing Play offers & library.db...")
                    self._refresh_sync(requery_offers=True)
                    self.sig_busy.emit(False, "Ready")
            elif action == "set_base":
                new_base = payload.get("base_sku") or DEFAULT_BASE_SKU
                if new_base in BASE_SKU_CHOICES:
                    if self.connected:
                        self.sig_busy.emit(True, "Syncing state...")
                        sync_res = self._refresh_sync(requery_offers=False)
                        live_stage = (sync_res or {}).get("live", {}).get("stage", "clean")
                        if live_stage in (STAGE_INITIAL, STAGE_ADD_ULTRA, "base-only", "complete"):
                            locked_sku = sync_res["live"]["base_sku"]
                            self.base_sku = locked_sku
                            self._emit_snapshot(self.sess._cached_offers or [], sync_res)
                            self._log("warn", f"Base plan locked to active subscription ({locked_sku}).")
                            self.sig_busy.emit(False, "Ready")
                            self.sig_toast.emit(False, f"Base plan locked to active {base_label(locked_sku)}")
                        else:
                            self.base_sku = new_base
                            self._log("ok", f"Base storage plan switched -> {new_base} ({base_label(new_base)})")
                            self._refresh_sync(requery_offers=False)
                            self.sig_busy.emit(False, "Ready")
                    else:
                        self.base_sku = new_base
                        self._log("ok", f"Base storage plan switched -> {new_base} ({base_label(new_base)})")
                        self.sig_snapshot.emit({"connected": False, "base_sku": self.base_sku, "alias": self.alias})
            elif action == "set_alias":
                new_a = sanitize_alias(payload.get("alias") or DEFAULT_ALIAS)
                self.alias = new_a
                self.store = StateStore(self.states_dir / f"{self.alias}.json")
                self._log("ok", f"Switched account alias -> {self.alias}")
                if self.connected:
                    self.sig_busy.emit(True, "Syncing alias state...")
                    self._refresh_sync(requery_offers=False)
                    self.sig_busy.emit(False, "Ready")
                else:
                    self.sig_snapshot.emit({"connected": False, "base_sku": self.base_sku, "alias": self.alias})
            elif action == "open_subs":
                if self.sess and self.adb:
                    self.sess.open_play_subscriptions()
                    self._log("ok", "Opened Google Play Subscriptions on device.")
            elif action == "restart_g1":
                if not self.connected:
                    self._do_connect(restart_g1=True)
                else:
                    self.sig_busy.emit(True, "Restarting Google One & re-attaching...")
                    self.sess.attach(restart_g1=True)
                    self._refresh_sync(requery_offers=True)
                    self.sig_busy.emit(False, "Ready")
                    self._log("ok", f"Re-attached to Google One (PID: {self.sess.g1_pid})")
            elif action == "run_stage":
                stage = payload["stage"]
                self._do_run_stage(stage)
            elif action == "run_auto":
                self._do_run_auto()
        except UserAborted as exc:
            self._log("warn", str(exc))
            self.sig_watch.emit(False, "", "")
            self.sig_busy.emit(False, "Cancelled")
            self.sig_toast.emit(False, str(exc))
            if self.connected:
                try:
                    self._refresh_sync(requery_offers=False)
                except Exception:
                    pass
        except (OfferSelectionError, StateError, RuntimeError, Exception) as exc:
            self._log("fail", str(exc))
            self.sig_watch.emit(False, "", "")
            if not self.connected:
                self.sig_snapshot.emit({
                    "connected": False,
                    "base_sku": self.base_sku,
                    "alias": self.alias,
                    "error": str(exc),
                })
            self.sig_busy.emit(False, "Error")
            self.sig_toast.emit(False, str(exc))

    def _check_update_before_connect(self):
        self.sig_busy.emit(True, "Checking for updates...")
        last_pct = [-5]

        def on_prog(written: int, total: int):
            mb = written / (1024 * 1024)
            if total > 0:
                pct = int(written * 100 / total)
                if pct - last_pct[0] >= 5 or written == total:
                    last_pct[0] = pct
                    tot_mb = total / (1024 * 1024)
                    self.sig_busy.emit(True, f"Downloading update: {pct}% ({mb:.1f}/{tot_mb:.1f} MB)")
            else:
                self.sig_busy.emit(True, f"Downloading update: {mb:.1f} MB")

        if check_and_apply_update(log_cb=self._log, progress_cb=on_prog):
            self._stop_all.set()
            self.sig_restarting.emit("Restarting with new update...")

    def _do_connect(self, restart_g1: bool = False):
        self.connected = False
        self.sig_busy.emit(True, "Connecting ADB & emulator...")
        if self.sess:
            try:
                self.sess.close(stop_server=False)
            except Exception:
                pass
        self.adb = AdbClient()
        self._log("info", f"ADB: {self.adb.exe}")
        serial = self.adb.pick()
        self._log("ok", f"Device online: {serial}")
        ensure_root(self.adb)
        self._log("ok", f"Root active ({'adbd' if self.adb.direct_root else 'su'})")

        self.dev_info = get_device_info(self.adb)
        accts = self.dev_info.get("accounts") or []
        self._log("ok", f"Google Account: {', '.join(accts) if accts else 'None detected'}")
        if len(accts) > 1:
            self._log("warn", "Multiple Google accounts on emulator — verify Play Store and Google One use the same account.")
        if self.alias == DEFAULT_ALIAS and accts:
            self.alias = sanitize_alias(accts[0])
        self.store = StateStore(self.states_dir / f"{self.alias}.json")

        self.sig_busy.emit(True, "Checking Billing 9.1.0 & frida-server...")
        self.sess = FridaSession(self.adb)
        self.sess.ensure_environment(self.dev_info)
        self._log("ok", f"frida-server {self.sess.frida_ver} listening on 27042")

        self.sig_busy.emit(True, "Attaching to Google One...")
        try:
            pid = self.sess.attach(restart_g1=restart_g1)
        except Exception:
            self._log("info", "Restarting Google One for clean attach...")
            pid = self.sess.attach(restart_g1=True)
        self._log("ok", f"Billing 9.1.0 ready (Google One PID: {pid})")

        self.sig_busy.emit(True, "Querying live Play offers & subscriptions...")
        self.connected = True
        try:
            sync_res = self._refresh_sync(requery_offers=True)
        except Exception:
            self.connected = False
            raise
        if sync_res and sync_res["live"]["stage"] != "clean":
            self.base_sku = sync_res["live"]["base_sku"]
        self.sig_busy.emit(False, "Connected")
        self.sig_toast.emit(True, f"Ready on {serial}")

    def _match_purchase(self, stage: str, purchases: list[dict], expected_prods: list[str], prev_tokens: set[str], old_token: str, base_sku: str):
        if stage == STAGE_STRIP_BASE:
            return select_strip_purchase(purchases, old_token, base_sku=base_sku)
        return select_stage_purchase(purchases, expected_prods, prev_tokens)

    def _do_run_stage(self, stage: str):
        if not self.connected:
            self._do_connect(restart_g1=False)

        self.sig_busy.emit(True, f"Preparing {stage}...")
        sync_res = self._refresh_sync(requery_offers=False)
        live = sync_res["live"]
        state = sync_res["state"]
        if live["stage"] in (STAGE_INITIAL, STAGE_ADD_ULTRA, "base-only", "complete"):
            active_base = live["base_sku"]
        else:
            active_base = self.base_sku or resolve_base_sku(state)

        validate_stage_state(stage, state, active_base, auto_renewing=live.get("auto_renewing", True))
        needed = products_for_query(stage, active_base)
        offers = self.sess.query_offers(needed)
        message = build_launch_message(stage, offers, state, active_base)

        purchases_before = self.sess.read_purchases()
        prev_tokens = {r.get("purchaseToken") for r in purchases_before if r.get("purchaseToken")}
        if message["oldToken"]:
            prev_tokens.add(message["oldToken"])

        self._cancel_watch.clear()
        self._force_check.clear()

        if message["oldToken"]:
            self.sess.acknowledge_purchase(message["oldToken"])

        self._log("info", f"Launching Play checkout for '{stage}' ({active_base})...")
        try:
            self.sess.launch(message)
        except Exception:
            self._log(
                "warn",
                "If Play showed 'Unable to change subscription plan': check internet/VPN (no 'Couldn\\'t load this page'), match Play & Google One Gmail, Resubscribe if cancelled, then click Restart Google One.",
            )
            raise

        lbl = base_label(active_base)
        hints = {
            STAGE_INITIAL: f"Step 1/3 — Check {lbl} + Gmail price due today, then tap Subscribe in Play.",
            STAGE_ADD_GMAIL: f"Recovery 1B — Keeping {lbl}, adding Gmail Add On. Check price and tap Subscribe.",
            STAGE_ADD_BASE: f"Recovery 1B — Keeping Gmail Add On, adding {lbl}. Check price and tap Subscribe.",
            STAGE_ADD_ULTRA: f"Step 2/3 — Check 'removing Gmail Professional Add On' & 0.00 due today, then tap Subscribe.",
            STAGE_STRIP_BASE: f"Step 3/3 — Check 'removing {lbl}' & 0.00 due today (Ultra only), then tap Subscribe.",
        }
        self.sig_watch.emit(True, stage, hints.get(stage, "Complete checkout in Play..."))

        purchase = None
        last_poll = 0.0
        t0 = time.monotonic()

        while not self._stop_all.is_set():
            if self._cancel_watch.is_set():
                raise UserAborted(f"Stage '{stage}' cancelled.")

            cb = self.sess.poll_purchase_cb()
            if cb is not None:
                code = cb.get("code")
                if code == 0:
                    self._log("ok", "Play returned RESULT_OK — reading library.db...")
                    for _ in range(8):
                        purchase = self._match_purchase(
                            stage, self.sess.read_purchases(), message["expectedProducts"], prev_tokens, message["oldToken"], active_base
                        )
                        if purchase:
                            break
                        time.sleep(0.75)
                    if purchase:
                        break
                elif code == 1:
                    purchase = self._match_purchase(
                        stage, self.sess.read_purchases(), message["expectedProducts"], prev_tokens, message["oldToken"], active_base
                    )
                    if purchase:
                        break
                    raise UserAborted(f"Play checkout closed/cancelled during '{stage}'.")
                else:
                    cb_msg = cb.get("message", "") or ""
                    self._log("warn", f"Play Billing callback code={code} ({cb_msg})")
                    if code == 5 or "not eligible" in cb_msg.lower():
                        self._log(
                            "warn",
                            "Google Play rejected plan change on this account. Wait 15-30m after Step 1, check Upgrade -> AI Ultra in Google One (region/VPN/age/Family group), or cancel in Open Play Subscriptions.",
                        )
                        raise StateError(f"Play rejected plan change (code={code}): {cb_msg or 'Not eligible'}")

            now = time.monotonic()
            if self._force_check.is_set() or (now - last_poll >= 1.3):
                if self._force_check.is_set():
                    self._log("info", "Checking library.db now...")
                self._force_check.clear()
                last_poll = now
                purchase = self._match_purchase(
                    stage, self.sess.read_purchases(), message["expectedProducts"], prev_tokens, message["oldToken"], active_base
                )
                if purchase:
                    self._log("ok", f"Order verified in library.db ({now - t0:.1f}s)!")
                    break

            time.sleep(0.25)

        if not purchase:
            raise StateError(f"Order for stage '{stage}' was not confirmed.")

        if stage in (STAGE_INITIAL, STAGE_ADD_GMAIL, STAGE_ADD_BASE):
            self.sess.acknowledge_purchase(purchase.get("purchaseToken") or "")

        offer_tokens = {row["product"]: row["offerToken"] for row in message["items"]}
        saved = self.store.record(purchase, offer_tokens, stage, base_sku=active_base)
        self._log("ok", f"Stage '{stage}' complete! Products: {saved['products']} (order: {purchase.get('orderId', '?')})")
        self.sig_watch.emit(False, "", "")
        self._refresh_sync(requery_offers=True)
        self.sig_busy.emit(False, f"Completed {stage}")
        self.sig_toast.emit(True, f"Stage '{stage}' verified!")

    def _do_run_auto(self):
        if not self.connected:
            self._do_connect(restart_g1=False)
        sync_res = self._refresh_sync(requery_offers=False)
        live = sync_res["live"]
        if live["stage"] == "complete":
            self._log("ok", f"Google AI Ultra is already active ({live['products']})!")
            self.sig_toast.emit(True, "AI Ultra is already active on this account!")
            return
        if live["stage"] == "other":
            raise StateError(
                f"Account has a non-Plan-A Google One subscription ({live['products']}). Cancel or finish it in Play Subscriptions."
            )
        if live["stage"] != "clean" and not live.get("auto_renewing", True):
            raise StateError(
                "Subscription is cancelled (auto-renew OFF). Open Play Subscriptions -> Resubscribe, click Refresh, then resume."
            )

        stages = auto_stages_from(live["stage"])
        self._log("info", f"Starting Fast 3-Step Auto from '{live['stage']}' -> {stages}")
        for stg in stages:
            self._do_run_stage(stg)
            if stg != STAGE_STRIP_BASE:
                self._log("info", "Settling Play subscription for 2s before next step...")
                time.sleep(2.0)
        self._log("ok", "All 3 stages finished! Verify AI Ultra (30 TB) in Google One & cancel auto-renew in Play.")
        self.sig_toast.emit(True, "Google AI Ultra 3-Step Flow Complete!")


class MainWindow(QMainWindow):
    def __init__(self, font_family: str):
        super().__init__()
        self.font_family = font_family
        self.theme_name = "dark"
        self.busy = False
        self.watching = False
        self.last_snapshot: dict = {}

        self.setWindowTitle("GEMINI ULTRA  •  arslon.ai")
        self.setWindowIcon(make_app_icon())
        self.setMinimumSize(500, 560)
        self.resize(1060, 760)
        self._layout_mode: str | None = None
        self._step1_stage: str = STAGE_INITIAL

        self.worker = BackendWorker(get_ui_states_dir())
        self.worker.sig_log.connect(self._on_log)
        self.worker.sig_snapshot.connect(self._on_snapshot)
        self.worker.sig_busy.connect(self._on_busy)
        self.worker.sig_watch.connect(self._on_watch)
        self.worker.sig_toast.connect(self._on_toast)
        self.worker.sig_restarting.connect(self._on_restarting)

        self._build_ui()
        self._apply_theme("dark")

        self.worker.enqueue("connect", {"restart_g1": False, "check_update": True})
        self._bg_thread = threading.Thread(target=self.worker.run_loop, name="BackendWorker", daemon=True)
        self._bg_thread.start()

    def _font(self, size: int = 10, weight: QFont.Weight = QFont.Weight.Normal) -> QFont:
        return QFont(self.font_family, size, weight)

    def _card(self, name: str = "Card") -> QFrame:
        f = QFrame()
        f.setObjectName(name)
        return f

    def _build_ui(self):
        root = QWidget()
        root.setObjectName("Root")
        self.setCentralWidget(root)

        outer = QVBoxLayout(root)
        outer.setContentsMargins(18, 16, 18, 12)
        outer.setSpacing(12)

        # ── Header ───────────────────────────────────────────────────────────
        hdr = QHBoxLayout()
        hdr.setSpacing(10)

        badge = QLabel("G1")
        badge.setObjectName("LogoBadge")
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setFixedSize(36, 36)
        badge.setFont(self._font(13, QFont.Weight.Bold))
        hdr.addWidget(badge)

        title_col = QVBoxLayout()
        title_col.setSpacing(1)
        self.lbl_title = QLabel("GEMINI ULTRA")
        self.lbl_title.setObjectName("TitleText")
        self.lbl_title.setFont(self._font(15, QFont.Weight.Bold))
        self.lbl_sub = QLabel("Billing 9.1.0 Multi-Item 3-Step Injector")
        self.lbl_sub.setObjectName("MutedText")
        self.lbl_sub.setFont(self._font(9, QFont.Weight.Medium))
        title_col.addWidget(self.lbl_title)
        title_col.addWidget(self.lbl_sub)
        hdr.addLayout(title_col)
        hdr.addStretch()

        self.pill_conn = QLabel("CONNECTING...")
        self.pill_conn.setObjectName("ConnPill")
        self.pill_conn.setFont(self._font(9, QFont.Weight.DemiBold))
        self.pill_conn.setFixedHeight(30)
        self.pill_conn.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hdr.addWidget(self.pill_conn)

        self.btn_refresh = QPushButton("Refresh")
        self.btn_refresh.setObjectName("GhostBtn")
        self.btn_refresh.setFont(self._font(9, QFont.Weight.Medium))
        self.btn_refresh.setFixedHeight(30)
        self.btn_refresh.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_refresh.clicked.connect(lambda: self.worker.enqueue("refresh"))
        hdr.addWidget(self.btn_refresh)

        self.btn_theme = QPushButton("Light")
        self.btn_theme.setObjectName("GhostBtn")
        self.btn_theme.setFont(self._font(9, QFont.Weight.Medium))
        self.btn_theme.setFixedHeight(30)
        self.btn_theme.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_theme.clicked.connect(self._toggle_theme)
        hdr.addWidget(self.btn_theme)

        outer.addLayout(hdr)

        # ── Responsive Scrollable Body (2 cols wide / 1 col narrow) ─────────
        self.scroll_area = QScrollArea()
        self.scroll_area.setObjectName("BodyScroll")
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        body_host = QWidget()
        body_host.setObjectName("BodyContainer")
        self.body_grid = QGridLayout(body_host)
        self.body_grid.setContentsMargins(0, 0, 2, 0)
        self.body_grid.setSpacing(12)

        self.left_panel = QWidget()
        self.left_panel.setObjectName("PanelContainer")
        left = QVBoxLayout(self.left_panel)
        left.setContentsMargins(0, 0, 0, 0)
        left.setSpacing(10)

        self.right_panel = QWidget()
        self.right_panel.setObjectName("PanelContainer")
        right = QVBoxLayout(self.right_panel)
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(10)

        # Card 1: Account + 3-Step Pipeline
        card_status = self._card()
        cs_lay = QVBoxLayout(card_status)
        cs_lay.setContentsMargins(16, 14, 16, 14)
        cs_lay.setSpacing(10)

        top_row = QHBoxLayout()
        lbl_sec1 = QLabel("ACCOUNT & STAGE")
        lbl_sec1.setObjectName("SectionLabel")
        lbl_sec1.setFont(self._font(8, QFont.Weight.Bold))
        top_row.addWidget(lbl_sec1)
        top_row.addStretch()
        self.pill_stage = QLabel("IDLE")
        self.pill_stage.setObjectName("StagePill")
        self.pill_stage.setFont(self._font(8, QFont.Weight.Bold))
        self.pill_stage.setFixedHeight(24)
        self.pill_stage.setAlignment(Qt.AlignmentFlag.AlignCenter)
        top_row.addWidget(self.pill_stage)
        cs_lay.addLayout(top_row)

        self.lbl_acct = QLabel("Account: Waiting for device...")
        self.lbl_acct.setObjectName("MainText")
        self.lbl_acct.setFont(self._font(11, QFont.Weight.DemiBold))
        self.lbl_acct.setWordWrap(True)
        cs_lay.addWidget(self.lbl_acct)

        self.lbl_device = QLabel("Device: —")
        self.lbl_device.setObjectName("MutedText")
        self.lbl_device.setFont(self._font(9))
        self.lbl_device.setWordWrap(True)
        cs_lay.addWidget(self.lbl_device)

        alias_row = QHBoxLayout()
        alias_row.setSpacing(8)
        lbl_al = QLabel("State Alias:")
        lbl_al.setObjectName("MutedText")
        lbl_al.setFont(self._font(9, QFont.Weight.Medium))
        self.inp_alias = QLineEdit(DEFAULT_ALIAS)
        self.inp_alias.setObjectName("InputField")
        self.inp_alias.setFont(self._font(9, QFont.Weight.Medium))
        self.inp_alias.setFixedHeight(30)
        self.inp_alias.setMinimumWidth(110)
        self.inp_alias.setMaximumWidth(200)
        self.btn_alias = QPushButton("Apply Alias")
        self.btn_alias.setObjectName("GhostBtn")
        self.btn_alias.setFont(self._font(9, QFont.Weight.Medium))
        self.btn_alias.setFixedHeight(30)
        self.btn_alias.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_alias.clicked.connect(lambda: self.worker.enqueue("set_alias", {"alias": self.inp_alias.text()}))
        alias_row.addWidget(lbl_al)
        alias_row.addWidget(self.inp_alias, 1)
        alias_row.addWidget(self.btn_alias)
        alias_row.addStretch()
        cs_lay.addLayout(alias_row)
        cs_lay.addSpacing(4)

        # 3-Step Visual Pipeline
        pipe = QHBoxLayout()
        pipe.setSpacing(8)
        self.step_pills: list[QLabel] = []
        for idx, text in enumerate(("01  Base + Gmail", "02  Add Ultra", "03  Ultra Only"), 1):
            sp = QLabel(text)
            sp.setObjectName("StepBoxIdle")
            sp.setAlignment(Qt.AlignmentFlag.AlignCenter)
            sp.setFont(self._font(9, QFont.Weight.DemiBold))
            sp.setFixedHeight(32)
            sp.setMinimumWidth(0)
            sp.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            pipe.addWidget(sp, 1)
            self.step_pills.append(sp)
        cs_lay.addLayout(pipe)
        left.addWidget(card_status)

        # Card 2: Base Storage SKU Selector
        card_base = self._card()
        cb_lay = QVBoxLayout(card_base)
        cb_lay.setContentsMargins(16, 12, 16, 14)
        cb_lay.setSpacing(8)
        lbl_sec2 = QLabel("BASE STORAGE SKU (STEP 1 ANCHOR)")
        lbl_sec2.setObjectName("SectionLabel")
        lbl_sec2.setFont(self._font(8, QFont.Weight.Bold))
        cb_lay.addWidget(lbl_sec2)

        seg_row = QHBoxLayout()
        seg_row.setSpacing(8)
        self.base_buttons: dict[str, QPushButton] = {}
        for sku, title in (("g1.30gb", "30GB"), ("g1.100gb", "100GB"), ("g1.200gb", "200GB")):
            b = QPushButton(f"{title}  ({sku})")
            b.setObjectName("SegActive" if sku == DEFAULT_BASE_SKU else "SegIdle")
            b.setFont(self._font(9, QFont.Weight.DemiBold))
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setFixedHeight(34)
            b.setMinimumWidth(0)
            b.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            b.clicked.connect(lambda _chk=False, s=sku: self.worker.enqueue("set_base", {"base_sku": s}))
            seg_row.addWidget(b, 1)
            self.base_buttons[sku] = b
        cb_lay.addLayout(seg_row)
        left.addWidget(card_base)

        # Card 3: Live Play Billing Prices
        card_prices = self._card()
        cp_lay = QVBoxLayout(card_prices)
        cp_lay.setContentsMargins(16, 12, 16, 12)
        cp_lay.setSpacing(6)
        lbl_sec3 = QLabel("LIVE GOOGLE PLAY BILLING 9.1.0 OFFERS")
        lbl_sec3.setObjectName("SectionLabel")
        lbl_sec3.setFont(self._font(8, QFont.Weight.Bold))
        cp_lay.addWidget(lbl_sec3)

        self.price_labels: dict[str, QLabel] = {}
        for sku, title in (
            ("g1.30gb", "30 GB Lite"),
            ("g1.100gb", "100 GB Plus"),
            ("g1.200gb", "200 GB"),
            (GMAIL_SKU, "Gmail Add On"),
            (ULTRA_SKU, "Google AI Ultra (30 TB)"),
        ):
            r = QHBoxLayout()
            k_lbl = QLabel(f"{title}  ({sku})")
            k_lbl.setObjectName("MutedText")
            k_lbl.setFont(self._font(9, QFont.Weight.Medium))
            v_lbl = QLabel("—")
            v_lbl.setObjectName("MainText")
            v_lbl.setFont(self._font(9, QFont.Weight.DemiBold))
            v_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            r.addWidget(k_lbl)
            r.addStretch()
            r.addWidget(v_lbl)
            cp_lay.addLayout(r)
            self.price_labels[sku] = v_lbl
        left.addWidget(card_prices)

        # Card 4: Actions
        card_act = self._card()
        ca_lay = QVBoxLayout(card_act)
        ca_lay.setContentsMargins(16, 14, 16, 14)
        ca_lay.setSpacing(10)

        self.btn_auto = QPushButton("Start 3-Step Auto Flow")
        self.btn_auto.setObjectName("PrimaryBtn")
        self.btn_auto.setFont(self._font(11, QFont.Weight.Bold))
        self.btn_auto.setFixedHeight(42)
        self.btn_auto.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_auto.clicked.connect(lambda: self.worker.enqueue("run_auto"))
        ca_lay.addWidget(self.btn_auto)

        # Watch controls (shown only while Play sheet is open)
        self.watch_bar = QFrame()
        self.watch_bar.setObjectName("WatchBox")
        wb_lay = QHBoxLayout(self.watch_bar)
        wb_lay.setContentsMargins(12, 8, 12, 8)
        wb_lay.setSpacing(8)
        self.lbl_watch = QLabel("Waiting for Play Subscribe...")
        self.lbl_watch.setObjectName("MainText")
        self.lbl_watch.setFont(self._font(9, QFont.Weight.DemiBold))
        self.btn_check_now = QPushButton("Check Now")
        self.btn_check_now.setObjectName("PrimaryBtnSmall")
        self.btn_check_now.setFont(self._font(9, QFont.Weight.Bold))
        self.btn_check_now.clicked.connect(self.worker.request_force_check)
        self.btn_cancel_watch = QPushButton("Cancel")
        self.btn_cancel_watch.setObjectName("GhostBtn")
        self.btn_cancel_watch.setFont(self._font(9, QFont.Weight.Medium))
        self.btn_cancel_watch.clicked.connect(self.worker.request_cancel_watch)
        wb_lay.addWidget(self.lbl_watch, 1)
        wb_lay.addWidget(self.btn_check_now)
        wb_lay.addWidget(self.btn_cancel_watch)
        self.watch_bar.hide()
        ca_lay.addWidget(self.watch_bar)

        steps_row = QHBoxLayout()
        steps_row.setSpacing(8)
        self.btn_s1 = QPushButton("Step 1: Base + Gmail")
        self.btn_s2 = QPushButton("Step 2: Add Ultra")
        self.btn_s3 = QPushButton("Step 3: Ultra Only")
        self.btn_s1.clicked.connect(lambda: self.worker.enqueue("run_stage", {"stage": self._step1_stage}))
        self.btn_s2.clicked.connect(lambda: self.worker.enqueue("run_stage", {"stage": STAGE_ADD_ULTRA}))
        self.btn_s3.clicked.connect(lambda: self.worker.enqueue("run_stage", {"stage": STAGE_STRIP_BASE}))
        for btn in (self.btn_s1, self.btn_s2, self.btn_s3):
            btn.setObjectName("GhostBtn")
            btn.setFont(self._font(9, QFont.Weight.DemiBold))
            btn.setFixedHeight(34)
            btn.setMinimumWidth(0)
            btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            steps_row.addWidget(btn, 1)
        ca_lay.addLayout(steps_row)

        util_row = QHBoxLayout()
        util_row.setSpacing(8)
        self.btn_subs = QPushButton("Open Play Subscriptions")
        self.btn_subs.setObjectName("GhostBtn")
        self.btn_subs.setFont(self._font(9, QFont.Weight.Medium))
        self.btn_subs.setFixedHeight(32)
        self.btn_subs.clicked.connect(lambda: self.worker.enqueue("open_subs"))

        self.btn_reattach = QPushButton("Restart Google One")
        self.btn_reattach.setObjectName("GhostBtn")
        self.btn_reattach.setFont(self._font(9, QFont.Weight.Medium))
        self.btn_reattach.setFixedHeight(32)
        self.btn_reattach.clicked.connect(lambda: self.worker.enqueue("restart_g1"))
        util_row.addWidget(self.btn_subs)
        util_row.addWidget(self.btn_reattach)
        ca_lay.addLayout(util_row)

        left.addWidget(card_act)

        # ── Right Column: Guidance & Activity Log ────────────────────────────
        card_guide = self._card()
        cg_lay = QVBoxLayout(card_guide)
        cg_lay.setContentsMargins(16, 12, 16, 14)
        cg_lay.setSpacing(6)
        lbl_sec4 = QLabel("STEP CHECKLIST")
        lbl_sec4.setObjectName("SectionLabel")
        lbl_sec4.setFont(self._font(8, QFont.Weight.Bold))
        cg_lay.addWidget(lbl_sec4)

        self.lbl_guide = QLabel(
            "1. Run Step 1 (Base + Gmail Add On) and tap Subscribe.\n"
            "2. Run Step 2 (Switch Gmail -> Ultra, 0.00 due today).\n"
            "3. Run Step 3 (Remove Base, keep Ultra Only, 0.00 today).\n"
            "4. Verify 30 TB Ultra in Google One & cancel auto-renew."
        )
        self.lbl_guide.setObjectName("MutedText")
        self.lbl_guide.setFont(self._font(9))
        self.lbl_guide.setWordWrap(True)
        cg_lay.addWidget(self.lbl_guide)
        right.addWidget(card_guide)

        card_log = self._card()
        cl_lay = QVBoxLayout(card_log)
        cl_lay.setContentsMargins(16, 12, 16, 12)
        cl_lay.setSpacing(8)
        log_hdr = QHBoxLayout()
        lbl_sec5 = QLabel("ACTIVITY LOG")
        lbl_sec5.setObjectName("SectionLabel")
        lbl_sec5.setFont(self._font(8, QFont.Weight.Bold))
        log_hdr.addWidget(lbl_sec5)
        log_hdr.addStretch()
        self.btn_clear = QPushButton("Clear")
        self.btn_clear.setObjectName("TinyBtn")
        self.btn_clear.setFont(self._font(8, QFont.Weight.Medium))
        self.btn_clear.clicked.connect(lambda: self.log_box.clear())
        log_hdr.addWidget(self.btn_clear)
        cl_lay.addLayout(log_hdr)

        self.log_box = QPlainTextEdit()
        self.log_box.setObjectName("LogBox")
        self.log_box.setReadOnly(True)
        self.log_box.setFont(self._font(9))
        self.log_box.setMinimumHeight(210)
        self.log_box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        cl_lay.addWidget(self.log_box)
        right.addWidget(card_log, 1)

        self.scroll_area.setWidget(body_host)
        outer.addWidget(self.scroll_area, 1)
        self._update_responsive_layout(self.width())

        # ── Footer ───────────────────────────────────────────────────────────
        ftr = QHBoxLayout()
        ftr.setSpacing(10)
        lbl_auth = QLabel("Author: arslon.ai")
        lbl_auth.setObjectName("MutedText")
        lbl_auth.setFont(self._font(9, QFont.Weight.DemiBold))

        btn_tg = QPushButton("Telegram: @darken_ai")
        btn_tg.setObjectName("LinkBtn")
        btn_tg.setFont(self._font(9, QFont.Weight.DemiBold))
        btn_tg.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_tg.clicked.connect(lambda: webbrowser.open("https://t.me/darken_ai"))

        ver = read_local_build_info().get("version") or "dev"
        self.lbl_footer_status = QLabel(f"{ver}  •  Initializing...")
        self.lbl_footer_status.setObjectName("MutedText")
        self.lbl_footer_status.setFont(self._font(9))
        self.lbl_footer_status.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.lbl_footer_status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

        ftr.addWidget(lbl_auth)
        ftr.addWidget(btn_tg)
        ftr.addWidget(self.lbl_footer_status, 1)
        outer.addLayout(ftr)

    def _update_responsive_layout(self, width: int):
        self.lbl_sub.setVisible(width >= 680)
        mode = "wide" if width >= 880 else "narrow"
        if mode == self._layout_mode:
            return
        self._layout_mode = mode
        self.body_grid.removeWidget(self.left_panel)
        self.body_grid.removeWidget(self.right_panel)
        if mode == "wide":
            self.body_grid.addWidget(self.left_panel, 0, 0, Qt.AlignmentFlag.AlignTop)
            self.body_grid.addWidget(self.right_panel, 0, 1)
            self.body_grid.setColumnStretch(0, 58)
            self.body_grid.setColumnStretch(1, 42)
            self.body_grid.setRowStretch(0, 1)
            self.body_grid.setRowStretch(1, 0)
            self.log_box.setMinimumHeight(280)
        else:
            self.body_grid.addWidget(self.left_panel, 0, 0, Qt.AlignmentFlag.AlignTop)
            self.body_grid.addWidget(self.right_panel, 1, 0)
            self.body_grid.setColumnStretch(0, 1)
            self.body_grid.setColumnStretch(1, 0)
            self.body_grid.setRowStretch(0, 0)
            self.body_grid.setRowStretch(1, 1)
            self.log_box.setMinimumHeight(210)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_responsive_layout(event.size().width())

    def _toggle_theme(self):
        self._apply_theme("light" if self.theme_name == "dark" else "dark")

    def _apply_theme(self, name: str):
        self.theme_name = name
        t = THEMES[name]
        self.btn_theme.setText("Dark" if name == "light" else "Light")
        self.setStyleSheet(f"""
            QWidget#Root {{
                background-color: {t['bg']};
                color: {t['text']};
                font-family: "{self.font_family}";
            }}
            QFrame#Card {{
                background-color: {t['surface']};
                border: 1px solid {t['border']};
                border-radius: 12px;
            }}
            QFrame#WatchBox {{
                background-color: {t['surface_alt']};
                border: 1px solid {t['border_strong']};
                border-radius: 10px;
            }}
            QLabel#LogoBadge {{
                background-color: {t['accent_bg']};
                color: {t['accent_fg']};
                border-radius: 10px;
            }}
            QLabel#TitleText, QLabel#MainText {{
                color: {t['text']};
            }}
            QLabel#MutedText {{
                color: {t['text_muted']};
            }}
            QLabel#SectionLabel {{
                color: {t['text_dim']};
                letter-spacing: 1px;
            }}
            QLabel#ConnPill {{
                background-color: {t['pill_idle_bg']};
                color: {t['pill_idle_fg']};
                border: 1px solid {t['border']};
                border-radius: 15px;
                padding: 0px 14px;
            }}
            QLabel#StagePill {{
                background-color: {t['pill_idle_bg']};
                color: {t['pill_idle_fg']};
                border: 1px solid {t['border']};
                border-radius: 12px;
                padding: 0px 12px;
            }}
            QLabel#StepBoxIdle {{
                background-color: {t['surface_alt']};
                color: {t['text_muted']};
                border: 1px solid {t['border']};
                border-radius: 8px;
            }}
            QLabel#StepBoxActive {{
                background-color: {t['accent_bg']};
                color: {t['accent_fg']};
                border: 1px solid {t['accent_bg']};
                border-radius: 8px;
            }}
            QLabel#StepBoxDone {{
                background-color: {t['surface_alt']};
                color: {t['text']};
                border: 1px solid {t['text']};
                border-radius: 8px;
            }}
            QLineEdit#InputField {{
                background-color: {t['surface_alt']};
                color: {t['text']};
                border: 1px solid {t['border']};
                border-radius: 8px;
                padding: 0px 10px;
            }}
            QLineEdit#InputField:focus {{
                border: 1px solid {t['text']};
            }}
            QPushButton#PrimaryBtn, QPushButton#PrimaryBtnSmall {{
                background-color: {t['accent_bg']};
                color: {t['accent_fg']};
                border: none;
                border-radius: 10px;
                padding: 6px 14px;
            }}
            QPushButton#PrimaryBtn:hover, QPushButton#PrimaryBtnSmall:hover {{
                background-color: {t['accent_hover']};
            }}
            QPushButton#PrimaryBtn:disabled, QPushButton#GhostBtn:disabled,
            QPushButton#SegIdle:disabled {{
                color: {t['text_dim']};
                background-color: {t['surface']};
                border: 1px solid {t['border']};
            }}
            QPushButton#SegActive:disabled {{
                color: {t['text']};
                background-color: {t['surface_alt']};
                border: 1px solid {t['border_strong']};
            }}
            QPushButton#GhostBtn {{
                background-color: {t['btn_bg']};
                color: {t['text']};
                border: 1px solid {t['border']};
                border-radius: 8px;
                padding: 0px 8px;
            }}
            QPushButton#GhostBtn:hover {{
                background-color: {t['btn_hover']};
                border: 1px solid {t['border_strong']};
            }}
            QPushButton#SegActive {{
                background-color: {t['accent_bg']};
                color: {t['accent_fg']};
                border: 1px solid {t['accent_bg']};
                border-radius: 8px;
            }}
            QPushButton#SegIdle {{
                background-color: {t['surface_alt']};
                color: {t['text_muted']};
                border: 1px solid {t['border']};
                border-radius: 8px;
            }}
            QPushButton#SegIdle:hover {{
                border: 1px solid {t['border_strong']};
                color: {t['text']};
            }}
            QPushButton#TinyBtn, QPushButton#LinkBtn {{
                background: transparent;
                color: {t['text_muted']};
                border: none;
                padding: 2px 6px;
            }}
            QPushButton#LinkBtn:hover, QPushButton#TinyBtn:hover {{
                color: {t['text']};
                text-decoration: underline;
            }}
            QPlainTextEdit#LogBox {{
                background-color: {t['log_bg']};
                color: {t['text_muted']};
                border: 1px solid {t['border']};
                border-radius: 8px;
                padding: 8px;
            }}
            QScrollArea#BodyScroll, QWidget#BodyContainer, QWidget#PanelContainer {{
                background: transparent;
                border: none;
            }}
            QScrollBar:vertical {{
                background: transparent;
                width: 6px;
                margin: 2px 0px;
            }}
            QScrollBar::handle:vertical {{
                background: {t['border_strong']};
                border-radius: 3px;
                min-height: 24px;
            }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
                height: 0px;
            }}
        """)

    def _on_log(self, level: str, msg: str):
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        tag = {"info": "*", "ok": "+", "warn": "!", "fail": "x"}.get(level, "*")
        self.log_box.appendPlainText(f"[{ts}] [{tag}] {msg}")

    def _on_busy(self, busy: bool, label: str):
        self.busy = busy
        self.lbl_footer_status.setText(label)
        self._sync_button_states()

    def _on_watch(self, active: bool, stage: str, hint: str):
        self.watching = active
        if active:
            self.lbl_watch.setText(hint)
            self.lbl_guide.setText(f"ACTIVE CHECK ({stage.upper()}):\n{hint}")
            self.watch_bar.show()
        else:
            self.watch_bar.hide()
            if self.last_snapshot:
                self._apply_stage_guidance(self.last_snapshot)
        self._sync_button_states()

    def _apply_stage_guidance(self, snap: dict):
        if not snap.get("connected"):
            self.lbl_guide.setText(
                "1. Start MuMu Player (Root + ADB) and click Refresh.\n"
                "2. Click 'Start 3-Step Auto Flow' (resumes automatically from any paid step).\n"
                "3. Verify 30 TB Ultra in Google One & cancel auto-renew in Play."
            )
            return
        live = snap.get("live") or {}
        st = live.get("stage", "clean")
        auto_renew = live.get("auto_renewing", True)
        base_sku = snap.get("base_sku") or DEFAULT_BASE_SKU
        if st not in ("clean", "complete", "other") and not auto_renew:
            self.lbl_guide.setText(
                "RECOVERY REQUIRED — SUBSCRIPTION CANCELLED:\n"
                "1. Click 'Open Play Subscriptions' below and tap 'Resubscribe'.\n"
                "2. Click 'Refresh' (top-right).\n"
                "3. Click 'Resume -> Finish AI Ultra' to complete remaining steps."
            )
            return
        guides = {
            "clean": (
                "1. Choose Base SKU (default 30GB) and click 'Start 3-Step Auto Flow'.\n"
                "2. Approve Step 1 (Base + Gmail), Step 2 (0.00 Ultra), Step 3 (0.00 Ultra Only).\n"
                "3. Verify 30 TB Ultra in Google One & cancel auto-renew in Play."
            ),
            "base-only": (
                f"RECOVERY DETECTED ({base_label(base_sku)} active without Gmail Add On):\n"
                "1. Click 'Recover -> Finish AI Ultra' (attaches Gmail Add On cleanly).\n"
                "2. Approve Add Gmail -> Add Ultra -> Ultra Only in Play."
            ),
            "gmail-only": (
                "RECOVERY DETECTED (Gmail Add On active without Base Plan):\n"
                f"1. Click 'Recover -> Finish AI Ultra' (attaches {base_label(base_sku)}).\n"
                "2. Approve Add Base -> Add Ultra -> Ultra Only in Play."
            ),
            STAGE_INITIAL: (
                "STEP 1 COMPLETE — READY FOR STEP 2:\n"
                "1. Ensure Google One Home loads cleanly (no 'Couldn't load this page').\n"
                "2. Click 'Resume Step 2 -> Step 3' (or 'Step 2: Add Ultra')."
            ),
            STAGE_ADD_ULTRA: (
                "STEP 2 COMPLETE — ONE STEP LEFT:\n"
                "1. Click 'Finish Step 3: Ultra Only' to drop the temporary Base plan (0.00 today).\n"
                "2. Verify 30 TB Ultra & cancel auto-renew via 'Open Play Subscriptions'."
            ),
            "complete": (
                "AI ULTRA (30 TB) IS ACTIVE!\n"
                "1. Confirm 30 TB inside Google One ('Restart Google One' if needed).\n"
                "2. Click 'Open Play Subscriptions' to cancel auto-renew."
            ),
            "other": (
                f"UNSUPPORTED ACTIVE PLAN ({', '.join(live.get('products') or [])}):\n"
                "Open Play Subscriptions to inspect/cancel incompatible storage tier before retrying."
            ),
        }
        self.lbl_guide.setText(guides.get(st, guides["clean"]))

    def _on_toast(self, ok_flag: bool, msg: str):
        prefix = "OK" if ok_flag else "Notice"
        self.lbl_footer_status.setText(f"{prefix}: {msg}")

    def _on_restarting(self, msg: str):
        self.lbl_footer_status.setText(msg)
        self.close()
        app = QApplication.instance()
        if app:
            app.quit()

    def _sync_button_states(self):
        lock = self.busy or self.watching
        for w in (self.btn_refresh, self.btn_reattach, self.btn_alias):
            w.setEnabled(not lock)

        connected = bool(self.last_snapshot.get("connected"))
        live = self.last_snapshot.get("live") or {}
        st = live.get("stage", "clean") if connected else "offline"
        auto_renew = live.get("auto_renewing", True) if connected else True

        base_locked = lock or (connected and st in (STAGE_INITIAL, STAGE_ADD_ULTRA, "base-only", "complete"))
        for b in self.base_buttons.values():
            b.setEnabled(not base_locked)

        if lock or not connected:
            for w in (self.btn_auto, self.btn_s1, self.btn_s2, self.btn_s3):
                w.setEnabled(False)
            return

        if st not in ("clean", "complete", "other") and not auto_renew:
            self.btn_auto.setEnabled(False)
            self.btn_s1.setEnabled(False)
            self.btn_s2.setEnabled(False)
            self.btn_s3.setEnabled(False)
            return

        self.btn_s1.setEnabled(st in ("clean", "base-only", "gmail-only"))
        self.btn_s2.setEnabled(st == STAGE_INITIAL)
        self.btn_s3.setEnabled(st == STAGE_ADD_ULTRA)
        self.btn_auto.setEnabled(st in ("clean", "base-only", "gmail-only", STAGE_INITIAL, STAGE_ADD_ULTRA))

    def _on_snapshot(self, snap: dict):
        self.last_snapshot = snap
        base_sku = snap.get("base_sku") or DEFAULT_BASE_SKU
        for sku, btn in self.base_buttons.items():
            btn.setObjectName("SegActive" if sku == base_sku else "SegIdle")
            btn.style().unpolish(btn)
            btn.style().polish(btn)

        if snap.get("alias"):
            self.inp_alias.setText(snap["alias"])

        if not snap.get("connected"):
            self.pill_conn.setText("DISCONNECTED")
            self.pill_stage.setText("OFFLINE")
            self.lbl_acct.setText("Emulator offline — start MuMu & click Refresh")
            self.lbl_device.setText("Device: Not connected")
            self._step1_stage = STAGE_INITIAL
            self.btn_s1.setText("Step 1: Base + Gmail")
            self.btn_auto.setText("Start 3-Step Auto Flow")
            self._apply_stage_guidance(snap)
            self._sync_button_states()
            return

        serial = snap.get("serial") or "?"
        self.pill_conn.setText(f"CONNECTED  •  {serial}")

        di = snap.get("dev_info") or {}
        accts = ", ".join(di.get("accounts") or ()) or "No Google account"
        self.lbl_acct.setText(accts)
        model = f"{di.get('brand', '')} {di.get('model', '')}".strip() or "Android"
        self.lbl_device.setText(
            f"{model}  •  Android {di.get('android', '?')}  •  {di.get('abi', '?')}  •  Frida {snap.get('frida_ver', '?')}  •  PID {snap.get('g1_pid', '?')}"
        )

        live = snap.get("live") or {}
        st = live.get("stage", "clean")
        auto_renew = live.get("auto_renewing", True)
        stage_labels = {
            "clean": "CLEAN  •  READY FOR STEP 1",
            "base-only": "RECOVERY  •  BASE ONLY -> ADD GMAIL",
            "gmail-only": "RECOVERY  •  GMAIL ONLY -> ADD BASE",
            STAGE_INITIAL: "STEP 1 DONE  •  READY FOR STEP 2",
            STAGE_ADD_ULTRA: "STEP 2 DONE  •  READY FOR STEP 3",
            "complete": "AI ULTRA ACTIVE",
            "other": "OTHER SUB ACTIVE",
        }
        if st not in ("clean", "complete", "other") and not auto_renew:
            self.pill_stage.setText("CANCELLED  •  RESUBSCRIBE IN PLAY")
        else:
            self.pill_stage.setText(stage_labels.get(st, st.upper()))

        if st == "base-only":
            self._step1_stage = STAGE_ADD_GMAIL
            self.btn_s1.setText("Recover: Add Gmail")
        elif st == "gmail-only":
            self._step1_stage = STAGE_ADD_BASE
            self.btn_s1.setText("Recover: Add Base")
        else:
            self._step1_stage = STAGE_INITIAL
            self.btn_s1.setText("Step 1: Base + Gmail")

        auto_labels = {
            "clean": "Start 3-Step Auto Flow",
            "base-only": "Recover & Finish AI Ultra",
            "gmail-only": "Recover & Finish AI Ultra",
            STAGE_INITIAL: "Resume: Step 2 -> Step 3",
            STAGE_ADD_ULTRA: "Finish: Step 3 (Ultra Only)",
            "complete": "AI Ultra Already Active",
            "other": "Unsupported Subscription Active",
        }
        if st not in ("clean", "complete", "other") and not auto_renew:
            self.btn_auto.setText("Resubscribe in Play First")
        else:
            self.btn_auto.setText(auto_labels.get(st, "Start 3-Step Auto Flow"))

        self._apply_stage_guidance(snap)
        self._sync_button_states()

        # Update 3-step pipeline pills
        states_order = [
            ("complete", (True, True, True), None),
            (STAGE_ADD_ULTRA, (True, True, False), 2),
            (STAGE_INITIAL, (True, False, False), 1),
            ("base-only", (False, False, False), 0),
            ("gmail-only", (False, False, False), 0),
            ("clean", (False, False, False), 0),
        ]
        done_flags = (False, False, False)
        active_idx = 0
        for name, flags, aidx in states_order:
            if st == name:
                done_flags, active_idx = flags, aidx
                break
        short_base = {"g1.30gb": "30GB", "g1.100gb": "100GB", "g1.200gb": "200GB"}.get(base_sku, "Base")
        titles = (f"01  {short_base} + Gmail", "02  Add Ultra", "03  Ultra Only")
        for i, sp in enumerate(self.step_pills):
            if done_flags[i]:
                sp.setObjectName("StepBoxDone")
                sp.setText(f"DONE  {titles[i]}")
            elif active_idx == i:
                sp.setObjectName("StepBoxActive")
                sp.setText(titles[i])
            else:
                sp.setObjectName("StepBoxIdle")
                sp.setText(titles[i])
            sp.style().unpolish(sp)
            sp.style().polish(sp)

        # Update prices
        summary = snap.get("offers_summary") or {}
        for sku, lbl in self.price_labels.items():
            ent = summary.get(sku) or {}
            reg = ent.get("regular") or "Not available"
            trials = ent.get("trials") or ()
            if trials and ent.get("regular"):
                lbl.setText(f"{reg}  ({len(trials)} free trials)")
            else:
                lbl.setText(reg)

    def closeEvent(self, event):
        self.worker.shutdown()
        if hasattr(self, "_bg_thread") and self._bg_thread.is_alive():
            self._bg_thread.join(timeout=1.5)
        super().closeEvent(event)


def launch_gui():
    app = QApplication(sys.argv)
    family = load_space_grotesk_family()
    app.setFont(QFont(family, 10))
    win = MainWindow(family)
    win.show()
    sys.exit(app.exec())
