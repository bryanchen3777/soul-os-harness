#!/usr/bin/env python3
"""SA-THIN-ENTRY-1 thin independent entry: loopback-only, closed-only.

Decision-complete scope (SA-THIN-ENTRY-1, mastermind Sol approved): this
file is new. The existing gateway assembly (``src/external_gateway/app.py``),
its carrier (``src/external_gateway/backends.py``), the config loader
(``configs/sa/registry.json`` + ``configs/sa/presets.json``), the release
file (``release/sa.json``), ``:8000`` and every Frozen contract are
untouched. Only this entry, its tests and the runbook are new/touched.

Two processes, two roles (never mixed):
  - ``:18765`` thin side (THIS file): loopback-only, closed-only. It reuses
    the production auth / routing / preset-loader path
    (``create_external_app`` + ``RegistryProvider`` +
    ``file_preset_loader`` + ``PresetRoutingBackend``) and then refuses
    every soul-access inbound at the instance door -- 403, before any
    upstream byte is sent and before any memory seam is touched.
  - ``:8000`` live side: unchanged (see ``scripts/run_server.py``).

Instance door (SA-THIN-ENTRY-1 seam):
  - ``_THIN_OPEN`` is process-local, ``False``, with no opener in this
    ticket. The door acts on THIS instance only: it never reads, writes,
    or flips the shared release file, and flipping that file cannot open
    this entry. A fresh process re-executes the same constant, so a
    restart stays closed by construction.
  - Closed refusal uses the frozen bridge copy
    (``LiveRefused(403, "forbidden", ...)``), so the outward app maps it
    to 403 exactly like a closed release gate -- zero forward, zero
    generate, zero memory write.

Fail-closed startup (exit 2, one fixed copy, nothing else printed):
  - registry / presets file missing, unreadable, or not JSON;
  - registry / presets bytes differ from the pinned e351541 content
    (re-read and SHA-256-compared on every start; drift refuses);
  - registry text carries the template marker ``do-not-deploy``;
  - registry fails ``RegistryProvider`` schema validation;
  - ``127.0.0.1:18765`` is already occupied (pre-flight bind probe).

The entry exposes NO ``--host`` / ``--port`` flags: the loopback bind is
structural, not configurable. Importing this module has zero side
effects: no file reads, no env reads, no port attach, no serving. Every
effect lives in ``main()`` behind ``__main__`` (same isolation idiom as
``scripts/run_server.py`` and ``scripts/serve_external_gateway.py``).

Start / stop (existing approved foreground pattern, no service install,
no background wrapper, no system service):
  foreground: .venv\\Scripts\\python.exe -B scripts\\serve_sa_thin.py
  stop:       Ctrl-C in that foreground window (same as the S8 gateway).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import http.client
import json
import logging
import os
import queue
import secrets
import socket
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import uvicorn
from fastapi import Request

from src.external_gateway.app import EXTERNAL_PORT
from src.external_gateway.app import create_external_app
from src.external_gateway.app import file_preset_loader
from src.external_gateway.backends import PresetRoutingBackend
from src.external_gateway.openai_shim import ChatMessage
from src.interfaces.external_auth import RegistryProvider
from src.soul_access import bridge as _sa_bridge
from src.soul_access import release as _sa_release
from src.soul_access import wiring as _sa_wiring

#: Loopback-only bind. No flag can change it (there is no --host/--port).
THIN_HOST = "127.0.0.1"

#: Module logger (overlay applied / persona unreadable lines only; never a
#: body, a token, or a key).
_LOGGER = logging.getLogger(__name__)

#: Thin port. Must stay the frozen outward port (asserted in tests).
THIN_PORT = 18765

assert THIN_PORT == EXTERNAL_PORT

#: Pinned e351541 content hashes (``configs/sa/registry.json`` +
#: ``configs/sa/presets.json``). Re-read and compared on every start;
#: any drift refuses startup. Lowercase hex, ``hashlib.sha256().hexdigest()``.
REGISTRY_SHA256 = "0bc2b327bb61bd41a47a59d9c8bc3ab8d4bef24325ea42b2e1dccbee9eed4b95"
PRESETS_SHA256 = "603abb6d09079d5d943fd5c446455ffdbc3c74e704ed27ba4b6d95da5d545f7c"

#: Production config defaults (same files the gateway carrier loads).
REGISTRY_DEFAULT = _REPO_ROOT / "configs" / "sa" / "registry.json"
PRESETS_DEFAULT = _REPO_ROOT / "configs" / "sa" / "presets.json"


def read_normalized_bytes(path) -> bytes:
    """Read a file with CRLF line endings normalized to LF.

    Windows checkouts store the pinned configs with CRLF while (at least)
    the registry pin was taken over LF content; comparing raw bytes would
    refuse startup on a clean checkout. Normalizing here keeps refusal
    semantics (drift still drifts) while accepting either checkout style.
    """
    return Path(path).read_bytes().replace(b"\r\n", b"\n")


def pin_hash_matches(raw: bytes, expected_sha256: str) -> bool:
    """Style-tolerant pin comparison: raw hash or CRLF-normalized hash.

    The two frozen pins were minted over different checkout styles
    (registry over LF bytes, presets over CRLF bytes), so neither
    raw-only nor normalized-only comparison can satisfy both pins at
    once. Accepting either style still pins the exact content: any real
    drift matches neither hash and still refuses.
    """
    if hashlib.sha256(raw).hexdigest() == expected_sha256:
        return True
    return hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest() == expected_sha256

#: The only startup refusal copy (fixed; carries no paths, no secrets).
_STARTUP_REFUSAL = "sa thin entry: startup refused."

#: The fixed closed-door refusal (same copy the frozen bridge uses).
_CLOSED_MESSAGE = "soul-access inbound closed"

#: Instance door: process-local, closed, no opener in this ticket. A fresh
#: process (restart) re-executes this constant, so restart stays closed.
_THIN_OPEN = False


#: SA-DOOR-MECH-1 note (additive): the controlled open path lives on
#: ``ThinControl`` (``close_door`` / ``install_registry`` / ``ready`` /
#: ``open_door``), instance-owned and default-closed; the module constant
#: above stays False for the legacy no-control handler path. ``--control``
#: sends one door command to the running entry and exits before any bind.


# -- SA-ENTRY-GATE-1 control plane (graceful shutdown, loopback-only) --------
#
# A loopback-only POST control endpoint lets the launcher stop THIS thin
# process without killing anything (no Stop-Process / taskkill / task_stop /
# os.kill anywhere in this file -- enforced by tests). Per start, a fresh
# random token is generated (``secrets``); the token lives ONLY in the
# control file (0600 best-effort, starting account) and in the verified
# request -- never in logs, never on stdout.
#
# Control file contents: run_id / pid / endpoint. The pid is inventory ONLY:
# no code path in this file (or its tests) uses it to terminate a process.
#
# Reply-first drain: after a verified shutdown request the endpoint replies
# 200 immediately, then refuses new work (draining), waits for in-flight work
# up to a finite timeout, closes the listener exactly once, signals the
# injected serving loop to exit (``should_exit``), releases
# resources, and returns normally, so the process ends and the loopback
# bind is released. A stuck drain still closes and releases
# but reports BLOCKED (it never hangs, never kills). Repeated shutdowns are
# idempotent. The control path never consults the release gate, so a closed
# production gate can still shut the process down.
#
# Real :18765 bind/serve needs a separate authorization and is NOT exercised
# here: the drills use a fake listener / fake clock / counting sender only.

#: Control endpoint path (POST only, loopback-only, checked per request).
CONTROL_ENDPOINT = "/internal/sa-thin/control"

#: Source addresses the control endpoint accepts (loopback only).
CONTROL_LOOPBACKS = ("127.0.0.1", "::1")

#: Default control-file location (per-user temp dir; tests inject tmp_path).
CONTROL_FILE_DEFAULT = str(
    Path(tempfile.gettempdir()) / "sa-thin-18765.control.json"
)

#: Drain states (also the reconciliation vocabulary for run_id events).
STATE_SERVING = "serving"
STATE_DRAINING = "draining"
STATE_SHUT = "shut"
STATE_BLOCKED = "blocked"


class ThinControl:
    """Loopback shutdown controller (pure logic; no sockets, no signals)."""

    def __init__(
        self,
        *,
        run_id=None,
        token=None,
        control_path=None,
        clock=None,
        drain_timeout_s=5.0,
        listener=None,
        sleeper=None,
        server=None,
        release_path=None,
        registry_path=None,
        presets_path=None,
    ):
        self.run_id = run_id if isinstance(run_id, str) and run_id else uuid.uuid4().hex
        self._token = (
            token if isinstance(token, str) and token else secrets.token_urlsafe(32)
        )
        self.control_path = (
            str(control_path) if control_path is not None else CONTROL_FILE_DEFAULT
        )
        self._clock = clock if clock is not None else time.monotonic
        try:
            self._drain_timeout = float(drain_timeout_s)
        except (TypeError, ValueError):
            self._drain_timeout = 5.0
        if self._drain_timeout <= 0:
            self._drain_timeout = 5.0
        self._listener = listener
        self._sleeper = sleeper if callable(sleeper) else (lambda s: time.sleep(s))
        self._poller = None  # test seam: called once per drain iteration.
        # SA-THIN-SHUTDOWN-FIX: the serving ``uvicorn.Server`` instance.
        # ``main()`` injects it via ``attach_server()``; ``_shutdown()``
        # flips ``should_exit`` so the serving loop returns and the process
        # ends (previously only the listener was closed and the loop kept
        # the process -- and :18765 -- alive). ``None`` keeps the pure-logic
        # (fake listener / no serve) path working unchanged.
        self._server = server
        self.state = STATE_SERVING
        self.inflight = 0
        self.events = []
        self._seq = 0
        self._listener_closed = False
        # -- SA-DOOR-MECH-1 dual-door state (instance-owned, default closed) ----
        # The instance door lives on THIS controller object: a fresh process
        # builds a fresh closed controller, so a restart never restores open.
        # Control operations (below) and inbound admission (the thin closed
        # handler) share ``_door_lock``: exactly one of them mutates or
        # consults the doors at a time.
        self._door_lock = threading.Lock()
        self._instance_open = False
        self._installed = False
        self._ready = False
        self._installed_run = None
        self._verified = None
        self.release_path = (
            str(release_path) if release_path is not None else None
        )
        self.registry_path = (
            str(registry_path) if registry_path is not None else None
        )
        self.presets_path = (
            str(presets_path) if presets_path is not None else None
        )
        self._provider = None
        self._record("started")

    # -- events (run_id reconciliation, never carries the token) -------------

    def _record(self, event, detail=""):
        self._seq += 1
        self.events.append(
            {"seq": self._seq, "event": event, "run_id": self.run_id, "detail": detail}
        )

    # -- control file (token + run_id + pid; 0600 best-effort; never logged) --

    def write_control_file(self):
        payload = {
            "run_id": self.run_id,
            "pid": os.getpid(),
            "token": self._token,
            "endpoint": CONTROL_ENDPOINT,
        }
        path = Path(self.control_path)
        path.write_text(json.dumps(payload), encoding="utf-8")
        try:
            os.chmod(path, 0o600)
        except (OSError, ValueError):
            pass
        self._record("control-file-written")
        return str(path)

    def read_token(self):
        """Return the token (only the launcher reads it back from the file)."""
        return self._token

    # -- SA-DOOR-MECH-1 dual-door control (instance door + shared release) ------
    #
    # Two doors, one admission: the instance door (this object, default
    # closed) and the shared release file (open only when it hot-reads
    # ``{"status": "open"}`` right now). Inbound is admitted only while BOTH
    # are open. Every method returns the existing control shape
    # ``(status, payload)`` with ``status`` / ``run_id`` / ``state`` keys.
    # ``close_door`` never reads the configs, so drift can never block a
    # re-close. ``install_registry`` / ``open_door`` re-read and re-verify
    # the pinned dual hashes from disk on every call and drive the service's
    # actual ``RegistryProvider.update()`` with those same verified bytes
    # (snapshot semantics are the provider's own, untouched here).

    def attach(self, provider=None, *, registry_path=None, presets_path=None,
               release_path=None):
        """Bind the service's actual config/provider handles (no copies).

        ``provider`` must be the live ``RegistryProvider`` the app serves
        from; ``install_registry`` calls its ``update()`` with the freshly
        verified bytes. Paths override the constructor values when given.
        """
        if provider is not None:
            self._provider = provider
        if registry_path is not None:
            self.registry_path = str(registry_path)
        if presets_path is not None:
            self.presets_path = str(presets_path)
        if release_path is not None:
            self.release_path = str(release_path)
        self._record("attached")
        return self

    def attach_server(self, server):
        """Inject the serving ``uvicorn.Server`` (SA-THIN-SHUTDOWN-FIX).

        ``main()`` calls this exactly once before serving. ``_shutdown()``
        then sets ``server.should_exit = True`` so the serving loop returns
        and the process ends normally. Accepts ``None`` (detach, restores
        the pure-logic path). Returns ``self`` for chaining.
        """
        self._server = server
        self._record("server-attached")
        return self

    def is_instance_open(self) -> bool:
        """Report the instance door (default closed, restart-closed)."""
        with self._door_lock:
            return self._instance_open

    def is_shared_open(self) -> bool:
        """Hot-read the shared release file (fail-closed on any fault)."""
        if self.release_path is None:
            return False
        return _sa_release.is_live_inbound_open(self.release_path)

    def _door_payload(self, status, extra=None):
        payload = {
            "status": status,
            "run_id": self.run_id,
            "state": self.state,
            "instance_open": self._instance_open,
            "shared_open": self.is_shared_open(),
            "installed": self._installed,
            "ready": self._ready,
        }
        if extra:
            payload.update(extra)
        return payload

    @staticmethod
    def _atomic_write_json(path, obj) -> None:
        """Replace ``path`` with ``obj`` atomically (tmp + rename, same dir)."""
        target = Path(path)
        tmp = target.parent / (".tmp-%s-%s" % (uuid.uuid4().hex, target.name))
        tmp.write_text(json.dumps(obj), encoding="utf-8")
        os.replace(tmp, target)

    def _read_verify(self):
        """Re-read configs and pin them to the dual content hashes.

        Returns ``(True, (reg_parsed, pre_parsed))`` or
        ``(False, reason)``. Any fault (missing / unreadable / unparsable /
        hash drift / template marker) refuses -- never a partial install.
        """
        if self.registry_path is None or self.presets_path is None:
            return (False, "config-paths-unset")
        try:
            reg_raw = Path(self.registry_path).read_bytes()
        except (OSError, ValueError):
            return (False, "registry-unreadable")
        if not pin_hash_matches(reg_raw, REGISTRY_SHA256):
            return (False, "registry-drift")
        reg_raw = reg_raw.replace(b"\r\n", b"\n")
        try:
            reg_parsed = json.loads(reg_raw.decode("utf-8"))
        except (ValueError, TypeError, UnicodeDecodeError):
            return (False, "registry-bad-json")
        try:
            if "do-not-deploy" in reg_raw.decode("utf-8"):
                return (False, "registry-template-marker")
        except (ValueError, UnicodeDecodeError):
            return (False, "registry-bad-json")
        try:
            pre_raw = Path(self.presets_path).read_bytes()
        except (OSError, ValueError):
            return (False, "presets-unreadable")
        if not pin_hash_matches(pre_raw, PRESETS_SHA256):
            return (False, "presets-drift")
        pre_raw = pre_raw.replace(b"\r\n", b"\n")
        try:
            pre_parsed = json.loads(pre_raw.decode("utf-8"))
        except (ValueError, TypeError, UnicodeDecodeError):
            return (False, "presets-bad-json")
        return (True, (reg_parsed, pre_parsed))

    def _shared_closed(self) -> bool:
        return self._confirm_shared_closed()

    def _confirm_shared_closed(self) -> bool:
        """Strict shared readback: True only on an explicit closed read.

        A missing file, an unreadable file, bad JSON, a non-object payload,
        or any status other than ``"closed"`` all read as UNCONFIRMED
        (False). ``is_shared_open()`` (used for admission) stays fail-closed
        in the other direction; this helper is the only readback the
        re-close paths trust, so a read/write fault can never be reported
        as a confirmed close.
        """
        if self.release_path is None:
            return False
        try:
            raw = Path(self.release_path).read_text(encoding="utf-8")
        except (OSError, ValueError):
            return False
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return False
        return isinstance(data, dict) and data.get("status") == "closed"

    def _write_shared_closed(self) -> bool:
        """Atomically write closed and strictly read it back (shared logic).

        Returns True only when the readback confirms ``closed``; any write
        or read fault returns False. ``close_door`` and the drift re-close
        in ``open_door`` share this helper.
        """
        if self.release_path is None:
            return False
        try:
            self._atomic_write_json(self.release_path, {"status": "closed"})
        except Exception:
            return False
        return self._confirm_shared_closed()

    def close_door(self):
        """One-shot dual re-close (idempotent; never blocked by drift).

        Closes the instance door FIRST, then atomically replaces the shared
        release with closed and reads it back to confirm; revokes the ready
        qualification. Configs are never read, so a drifted config cannot
        block a re-close. On a shared-write/confirm fault the instance door
        is still closed and the reply is 500 (never a false closed claim).
        """
        with self._door_lock:
            self._instance_open = False
            self._ready = False
            self._record("instance-closed")
            if self.release_path is None:
                self._record("shared-close-skipped", "no-release-path")
                return (200, self._door_payload("ok"))
            try:
                self._atomic_write_json(self.release_path, {"status": "closed"})
            except Exception as exc:
                self._record("shared-close-failed", type(exc).__name__)
                return (500, self._door_payload("close-failed"))
            if not self._confirm_shared_closed():
                self._record("shared-close-unconfirmed")
                return (500, self._door_payload("close-failed"))
            self._record("shared-closed", "confirmed")
            return (200, self._door_payload("ok"))

    def install_registry(self):
        """Install the verified snapshot; both doors must already be closed.

        Re-reads and re-verifies the dual hashes, then calls the service's
        actual ``RegistryProvider.update()`` with those same verified bytes.
        A bad candidate raises inside ``update()`` and the old snapshot keeps
        serving (provider snapshot semantics, untouched here).
        """
        with self._door_lock:
            if self._instance_open or not self._shared_closed():
                self._record("install-refused", "doors-not-both-closed")
                return (
                    409,
                    self._door_payload("refused", {"reason": "doors-not-both-closed"}),
                )
            if self._provider is None:
                self._record("install-refused", "provider-unattached")
                return (
                    409,
                    self._door_payload("refused", {"reason": "provider-unattached"}),
                )
            ok, data = self._read_verify()
            if not ok:
                self._record("install-refused", data)
                return (409, self._door_payload("refused", {"reason": data}))
            reg_parsed, _pre_parsed = data
            try:
                self._provider.update(reg_parsed)
            except Exception as exc:
                self._record("install-refused", "snapshot-rejected=%s" % type(exc).__name__)
                return (
                    409,
                    self._door_payload("refused", {"reason": "snapshot-rejected"}),
                )
            self._installed = True
            self._installed_run = self.run_id
            self._ready = False
            self._verified = {
                "registry_sha": REGISTRY_SHA256,
                "presets_sha": PRESETS_SHA256,
            }
            self._record("installed")
            return (200, self._door_payload("ok"))

    def ready(self):
        """Confirm readiness: both doors closed AND a verified snapshot held.

        Forces the triple check (instance closed + shared closed + installed
        in this run) before arming ``open_door``. Never opens anything.
        """
        with self._door_lock:
            if self._instance_open or not self._shared_closed():
                self._record("ready-refused", "doors-not-both-closed")
                return (
                    409,
                    self._door_payload("refused", {"reason": "doors-not-both-closed"}),
                )
            if not self._installed or self._installed_run != self.run_id:
                self._record("ready-refused", "not-installed")
                return (
                    409,
                    self._door_payload("refused", {"reason": "not-installed"}),
                )
            if self._verified is None:
                self._record("ready-refused", "no-verified-snapshot")
                return (
                    409,
                    self._door_payload("refused", {"reason": "no-verified-snapshot"}),
                )
            ok, _data = self._read_verify()
            if not ok:
                self._record("ready-refused", _data)
                return (409, self._door_payload("refused", {"reason": _data}))
            self._ready = True
            self._record("ready")
            return (200, self._door_payload("ok"))

    def open_door(self):
        """Open both doors in order: shared first, instance last.

        Requires installed + ready in this same run. Re-verifies the dual
        hashes first; any drift re-closes both doors immediately and stops
        the ticket (409, never half-open). A restart (fresh controller)
        starts closed by construction and never restores open.
        """
        with self._door_lock:
            if not (
                self._installed
                and self._ready
                and self._installed_run == self.run_id
            ):
                self._record("open-refused", "not-installed-or-ready")
                return (
                    409,
                    self._door_payload(
                        "refused", {"reason": "not-installed-or-ready"}
                    ),
                )
            ok, _data = self._read_verify()
            if not ok:
                self._instance_open = False
                self._ready = False
                if self.release_path is not None:
                    if self._write_shared_closed():
                        self._record("drift-reclosed", _data)
                    else:
                        self._record("drift-reclose-unconfirmed", _data)
                else:
                    self._record("drift-reclosed", _data)
                return (
                    409,
                    self._door_payload("refused", {"reason": _data}),
                )
            if self.release_path is None:
                self._record("open-refused", "no-release-path")
                return (
                    409,
                    self._door_payload("refused", {"reason": "no-release-path"}),
                )
            try:
                self._atomic_write_json(self.release_path, {"status": "open"})
            except Exception as exc:
                self._record("open-failed", "shared-write=%s" % type(exc).__name__)
                self._instance_open = False
                return (500, self._door_payload("open-failed"))
            if not self.is_shared_open():
                self._record("open-failed", "shared-unconfirmed")
                self._instance_open = False
                return (500, self._door_payload("open-failed"))
            self._record("shared-opened", "confirmed")
            self._instance_open = True
            self._record("instance-opened")
            return (200, self._door_payload("ok"))

    # -- in-flight tracking ---------------------------------------------------

    @contextmanager
    def track(self):
        """Bracket one unit of work (drain waits for these to finish)."""
        if self.state != STATE_SERVING:
            raise _ControlRefused(503, "draining")
        self.inflight += 1
        try:
            yield
        finally:
            self.inflight -= 1

    # -- POST endpoint logic (pure; the ASGI wrapper only adapts I/O) --------

    def handle_post(self, client_host, body):
        """Decide one control POST. Returns ``(status, payload)``.

        Reply-first: on a verified shutdown the returned 200 payload is
        composed BEFORE the drain runs; the drain then executes and its
        outcome is visible in ``state`` / ``events`` (reconciliation), not
        by changing the already-composed reply.
        """
        if client_host not in CONTROL_LOOPBACKS:
            return (403, {"status": "forbidden", "run_id": self.run_id})
        presented = body.get("token") if isinstance(body, dict) else None
        if not isinstance(presented, str) or not hmac.compare_digest(
            presented, self._token
        ):
            self._record("shutdown-unauthorized")
            return (401, {"status": "unauthorized", "run_id": self.run_id})
        command = body.get("command") if isinstance(body, dict) else None
        if command == "shutdown":
            return self._shutdown()
        if command == "status":
            return (
                200,
                {
                    "status": "ok",
                    "run_id": self.run_id,
                    "state": self.state,
                    "inflight": self.inflight,
                },
            )
        # -- SA-DOOR-MECH-1 door commands: loopback + token (above) plus an
        # explicit run_id match. A wrong or missing run_id refuses 401 with
        # zero state change, exactly like a wrong token. ``panic-close`` is a
        # direct ``close_door()`` call (one-shot dual re-close, idempotent).
        if command in ("close", "install", "ready", "open", "panic-close"):
            presented_run = body.get("run_id") if isinstance(body, dict) else None
            if not isinstance(presented_run, str) or not hmac.compare_digest(
                presented_run, self.run_id
            ):
                self._record("door-unauthorized")
                return (401, {"status": "unauthorized", "run_id": self.run_id})
            if command == "close" or command == "panic-close":
                return self.close_door()
            if command == "install":
                return self.install_registry()
            if command == "ready":
                return self.ready()
            if command == "open":
                return self.open_door()
        return (400, {"status": "bad-command", "run_id": self.run_id})

    # -- shutdown (idempotent; BLOCKED on drain anomaly) ----------------------

    def _shutdown(self):
        if self.state in (STATE_SHUT, STATE_BLOCKED):
            self._record("shutdown-repeat")
            return (
                200,
                {"status": "ok", "run_id": self.run_id, "state": self.state},
            )
        reply = (200, {"status": "ok", "run_id": self.run_id, "state": STATE_DRAINING})
        self.state = STATE_DRAINING
        self._record("drain-begin", "inflight=%d" % self.inflight)
        drained = self._drain()
        self._close_listener()
        self._listener = None
        self._signal_server()
        if drained:
            self.state = STATE_SHUT
            self._record("shut")
        else:
            self.state = STATE_BLOCKED
            self._record("blocked", "inflight=%d" % self.inflight)
        return reply

    def _signal_server(self):
        """Ask the injected serving loop to exit (SA-THIN-SHUTDOWN-FIX).

        Sets ``server.should_exit = True`` on the ``uvicorn.Server`` that
        ``main()`` injected via ``attach_server()``. Runs on BOTH the shut
        and the blocked paths: even a stuck drain must still release the
        serving loop so the process ends (blocked reports via ``state`` /
        ``result_code``, never by hanging). ``None`` (pure-logic path) is
        a no-op; a faulty server object never breaks the shutdown reply.
        """
        server = self._server
        if server is None:
            return
        try:
            server.should_exit = True
        except Exception:
            return
        self._record("server-signalled")

    def _drain(self):
        deadline = self._clock() + self._drain_timeout
        while self.inflight > 0:
            if self._poller is not None:
                try:
                    self._poller()
                except Exception:
                    pass
            if self.inflight <= 0:
                break
            if self._clock() >= deadline:
                return False
            try:
                self._sleeper(0.01)
            except Exception:
                pass
        return True

    def _close_listener(self):
        if self._listener_closed:
            return
        self._listener_closed = True
        listener = self._listener
        if listener is None:
            self._record("listener-released", "none")
            return
        try:
            listener.close()
        except Exception as exc:
            self._record("listener-released", "close-fault=%s" % type(exc).__name__)
            return
        self._record("listener-released", "closed")

    @property
    def result_code(self):
        """Normal-return code: 0 shut, 3 blocked, 1 still serving/draining."""
        if self.state == STATE_SHUT:
            return 0
        if self.state == STATE_BLOCKED:
            return 3
        return 1


class _ControlRefused(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


def mount_control_route(app, control):
    """Register the loopback-only POST control route (additive).

    Only ``serve_sa_thin`` calls this; the frozen gateway assembly is
    untouched (this inserts one route object on the already-built app
    instance ahead of the catch-all). The handler enforces, per request:
    loopback source -> token -> command. It never consults the release
    gate, so shutdown works while the production gate is closed.
    """
    from fastapi.responses import JSONResponse
    from fastapi.routing import APIRoute

    async def _control_endpoint(request: Request):
        try:
            scope_client = (request.scope or {}).get("client")
            host = scope_client[0] if scope_client else None
        except Exception:
            host = None
        try:
            body = await request.json()
        except Exception:
            body = None
        status, payload = control.handle_post(host, body)
        return JSONResponse(status_code=status, content=payload)

    route = APIRoute(CONTROL_ENDPOINT, endpoint=_control_endpoint, methods=["POST"])
    try:
        app.routes.insert(0, route)
    except Exception:
        try:
            app.router.routes.insert(0, route)
        except Exception:
            pass
    return route


#: Think-off prerequisite for the thin ``/responses`` route below
#: (SA-THIN-VOICE-ASSEMBLY-1 replay note): the route calls
#: ``thin_scrubbed_responses_body`` unconditionally and the ticket's own
#: tests import ``THIN_THINK_OFF_KEYS`` + ``thin_scrubbed_responses_body``,
#: so the deny list and the two copy-on-strip helpers ride along here.
#: Origin: PERF-SA-STREAM-001 (still unmerged; only this scrub trio is
#: transplanted -- its first-byte-retry / chunk-split helpers are NOT).
#: Explicit think-off deny list: client-supplied top-level keys that would
#: otherwise ride the shim passthrough verbatim into the upstream payload.
#: Any key here is dropped before the upstream POST so the provider never
#: spends time thinking on the voice path. Strip-only by design.
THIN_THINK_OFF_KEYS = frozenset({
    "reasoning",
    "reasoning_effort",
    "reasoning_max_tokens",
    "thinking",
    "think",
    "enable_thinking",
    "thought",
    "show_reasoning",
    "include_reasoning",
})


def strip_thin_thinking_params(passthrough):
    """Drop think-inducing keys from one passthrough/body mapping (copy-on-strip).

    Returns ``None`` for ``None`` and returns non-dict input untouched, so a
    missing/odd passthrough reads exactly as before. When no denied key is
    present the ORIGINAL object is returned (zero behavior delta, identity
    preserved); otherwise a shallow copy minus ``THIN_THINK_OFF_KEYS`` is
    returned and the input is never mutated.
    """
    if passthrough is None or not isinstance(passthrough, dict):
        return passthrough
    if not THIN_THINK_OFF_KEYS.intersection(passthrough.keys()):
        return passthrough
    return {k: v for k, v in passthrough.items() if k not in THIN_THINK_OFF_KEYS}


def thin_scrubbed_responses_body(body):
    """Scrub one Responses request body for the native forward (copy-on-strip).

    Non-dict bodies (list/str/None/...) ride through untouched -- the native
    carrier serves them verbatim on the classic path. Dict bodies lose the
    ``THIN_THINK_OFF_KEYS`` entries (same deny list as the chat path); clean
    dicts return the identical object.
    """
    return strip_thin_thinking_params(body)


def mount_responses_route(app, registry, loader):
    """Register the native Responses routes (SA-RESPONSES-NATIVE-1, additive).

    Mounts one exact ``POST /{soul}/primary/v1/responses``
    route per soul (rem/mai/ruka/akane/mahiru) on the given app, ahead of
    the catch-all. Each request is admitted in order: Bearer extract (401),
    authenticate (401), resolve_route (404), agent-map check (500),
    preset load (404 unknown preset / 500 broken or missing key), provider
    + name + model pin (non-ollama or non-native model -> 404),
    authorize_route (403), body read (400), then the body is forwarded
    VERBATIM via ``responses_backend.forward_responses_request`` and the
    upstream JSON is returned VERBATIM. A truthy ``stream`` flag instead
    returns the upstream SSE byte stream VERBATIM as ``text/event-stream``
    (no JSON decode, no error-frame synthesis). There is no
    completions<->responses translation anywhere on this path. ``registry``
    is the live
    ``RegistryProvider`` (read fresh per request); ``loader`` is the
    ``file_preset_loader`` for the pinned presets file. Returns the five
    inserted routes (for introspection only; serving never consults them).
    """

    from fastapi.responses import JSONResponse
    from fastapi.responses import StreamingResponse
    from fastapi import BackgroundTasks
    from fastapi.routing import APIRoute

    from src.external_gateway.openai_shim import to_error
    from src.external_gateway.routing import SOUL_AGENT_MAP
    from src.interfaces.config import resolve_route
    from src.interfaces.external_auth import extract_bearer
    from src.interfaces.identity import authenticate
    from src.interfaces.identity import authorize_route
    from src.interfaces.schema import InterfaceError
    from src.soul_access import responses_backend as _responses_backend

    PRESET = _responses_backend.RESPONSES_PRESET_NAME

    def _make_endpoint(soul):
        async def _responses_endpoint(request: Request):
            try:
                raw_headers = [
                    (k.decode("latin-1"), v.decode("latin-1"))
                    for k, v in (request.scope.get("headers") or [])
                ]
            except Exception:
                raw_headers = []
            try:
                token, _headers = extract_bearer(raw_headers)
            except InterfaceError:
                _LOGGER.info(
                    "ext soul=%s preset=%s endpoint=responses status=401",
                    soul, PRESET,
                )
                return JSONResponse(
                    status_code=401,
                    content=to_error(401, "unauthorized", "Invalid credentials."),
                )
            try:
                snapshot = registry.current()
                client = authenticate(token, snapshot)
            except InterfaceError:
                _LOGGER.info(
                    "ext soul=%s preset=%s endpoint=responses status=401",
                    soul, PRESET,
                )
                return JSONResponse(
                    status_code=401,
                    content=to_error(401, "unauthorized", "Invalid credentials."),
                )
            except Exception:
                _LOGGER.info(
                    "ext soul=%s preset=%s endpoint=responses status=401",
                    soul, PRESET,
                )
                return JSONResponse(
                    status_code=401,
                    content=to_error(401, "unauthorized", "Invalid credentials."),
                )
            try:
                route = resolve_route(snapshot, soul, PRESET)
            except InterfaceError:
                _LOGGER.info(
                    "ext soul=%s preset=%s endpoint=responses status=404",
                    soul, PRESET,
                )
                return JSONResponse(
                    status_code=404,
                    content=to_error(404, "route_not_found", "Unknown route."),
                )
            if route.agent_id != SOUL_AGENT_MAP[soul]:
                _LOGGER.info(
                    "ext soul=%s preset=%s endpoint=responses status=500",
                    soul, PRESET,
                )
                return JSONResponse(
                    status_code=500,
                    content=to_error(
                        500, "invalid_route", "Invalid gateway route configuration."
                    ),
                )
            try:
                preset_obj = loader(PRESET)
            except InterfaceError as exc:
                if exc.status == 404:
                    _LOGGER.info(
                        "ext soul=%s preset=%s endpoint=responses status=404",
                        soul, PRESET,
                    )
                    return JSONResponse(
                        status_code=404,
                        content=to_error(404, "route_not_found", "Unknown route."),
                    )
                _LOGGER.info(
                    "ext soul=%s preset=%s endpoint=responses status=500",
                    soul, PRESET,
                )
                return JSONResponse(
                    status_code=500,
                    content=to_error(
                        500, "invalid_preset", "Invalid preset configuration."
                    ),
                )
            except Exception:
                _LOGGER.info(
                    "ext soul=%s preset=%s endpoint=responses status=500",
                    soul, PRESET,
                )
                return JSONResponse(
                    status_code=500,
                    content=to_error(
                        500, "invalid_preset", "Invalid preset configuration."
                    ),
                )
            if (
                getattr(preset_obj, "name", None) != PRESET
                or getattr(preset_obj, "provider", None) != "ollama"
                or getattr(preset_obj, "model", None)
                != _responses_backend.RESPONSES_MODEL
            ):
                _LOGGER.info(
                    "ext soul=%s preset=%s endpoint=responses status=404",
                    soul, PRESET,
                )
                return JSONResponse(
                    status_code=404,
                    content=to_error(404, "route_not_found", "Unknown route."),
                )
            try:
                authorize_route(client, route)
            except InterfaceError:
                _LOGGER.info(
                    "ext soul=%s preset=%s endpoint=responses status=403",
                    soul, PRESET,
                )
                return JSONResponse(
                    status_code=403,
                    content=to_error(403, "forbidden", "Route access is forbidden."),
                )
            try:
                body = await request.json()
            except Exception:
                _LOGGER.info(
                    "ext soul=%s preset=%s endpoint=responses status=400",
                    soul, PRESET,
                )
                return JSONResponse(
                    status_code=400,
                    content=to_error(
                        400, "invalid_request_error", "Invalid request."
                    ),
                )
            # SA-THIN-VOICE-ASSEMBLY-1: opt-in server-side voice assembly.
            # The caller sends only the current voice text (+ session_id via
            # the x-opencode-session header); the server prepends the full
            # persona, memory conclusions, and filtered history. Bodies
            # without the opt-in flag ride through byte-verbatim (existing
            # native/stream behavior unchanged). The SAGE snapshot is taken
            # from the raw body BEFORE assembly rewrites ``input``.
            try:
                voice_opted_in = isinstance(body, dict) and bool(
                    body.get(_responses_backend.VOICE_ASSEMBLE_KEY)
                )
            except Exception:
                voice_opted_in = False
            try:
                clean_voice_text = _responses_backend.extract_voice_text(body)
            except Exception:
                clean_voice_text = ""
            if voice_opted_in:
                try:
                    body = _responses_backend.assemble_responses_context(
                        body,
                        soul=soul,
                        session_id=(
                            request.headers.get("x-opencode-session") or None
                        ),
                    )
                except Exception:
                    pass
            # PERF-SA-STREAM-001 think-off: drop think-inducing keys from a
            # copy before the verbatim native forward (upstream default off).
            body = thin_scrubbed_responses_body(body)
            try:
                result = _responses_backend.forward_responses_request(
                    body,
                    getattr(preset_obj, "base_url", None),
                    getattr(preset_obj, "api_key", None),
                    timeout_s=_responses_backend.RESPONSE_TIMEOUT_S,
                    session_id=(
                        request.headers.get("x-opencode-session") or None
                    ),
                )
            except InterfaceError as exc:
                _LOGGER.info(
                    "ext soul=%s preset=%s endpoint=responses status=%s",
                    soul, PRESET, exc.status,
                )
                return JSONResponse(
                    status_code=exc.status,
                    content=to_error(exc.status, exc.code, exc.message),
                )
            if len(result) == 3:
                status, data, is_stream = result
            else:
                status, data = result
                is_stream = False
            _LOGGER.info(
                "ext soul=%s preset=%s endpoint=responses status=%s",
                soul, PRESET, status,
            )
            # SA-THIN-VOICE-ASSEMBLY-1: queue the clean voice turn for SAGE
            # sedimentation AFTER the response completes (a response-owned
            # BackgroundTasks, so the forward chain is never blocked). Voice
            # opt-in only: existing traffic keeps zero memory writes. The
            # stream path carries the user turn with an empty assistant side
            # (collecting chunk text would require a buffering middleman,
            # which the ticket forbids); the non-stream path carries both.
            _voice_bg = BackgroundTasks()
            if voice_opted_in:
                try:
                    if not is_stream:
                        _assistant_text = (
                            _responses_backend.extract_assistant_text(data)
                        )
                    else:
                        _assistant_text = ""
                    if clean_voice_text:
                        from src.voice import (
                            responses_context_builder as _ctx_builder
                        )
                        _voice_session = (
                            request.headers.get("x-opencode-session") or None
                        )

                        async def _enqueue_voice_turn():
                            try:
                                _ctx_builder.queue_clean_conversation(
                                    _voice_session,
                                    soul,
                                    clean_voice_text,
                                    _assistant_text,
                                )
                            except Exception:
                                pass

                        # Async closure on purpose: awaited inline on the
                        # serving/pump loop, never via the worker threadpool
                        # (the body is a non-blocking queue put).
                        _voice_bg.add_task(_enqueue_voice_turn)
                except Exception:
                    pass
            if is_stream:
                _payload_gen = data

                async def _sse_iter():
                    try:
                        for _chunk in _payload_gen:
                            try:
                                if await request.is_disconnected():
                                    break
                            except Exception:
                                break
                            yield _chunk
                    finally:
                        try:
                            _close = getattr(_payload_gen, "close", None)
                            if callable(_close):
                                _close()
                        except Exception:
                            pass

                return StreamingResponse(
                    _sse_iter(),
                    status_code=status,
                    media_type="text/event-stream",
                    headers={
                        "Cache-Control": "no-cache",
                        "Connection": "keep-alive",
                        "X-Accel-Buffering": "no",
                    },
                    background=_voice_bg,
                )
            return JSONResponse(
                status_code=status, content=data, background=_voice_bg
            )

        return _responses_endpoint

    mounted = []
    for soul in _responses_backend.RESPONSES_SOULS:
        path = "/%s/%s/v1/responses" % (soul, PRESET)
        route = APIRoute(path, endpoint=_make_endpoint(soul), methods=["POST"])
        try:
            app.routes.insert(0, route)
        except Exception:
            try:
                app.router.routes.insert(0, route)
            except Exception:
                pass
        mounted.append(route)
    return mounted


def mount_chat_completions_route(app, registry, loader, *, backend=None,
                                 soul_live_handler=None, soul_overlay_fn=None):
    """Register the Fish chat routes (SA-THIN-CHAT-1, additive).

    Mounts one exact ``/{soul}/primary/v1/chat/completions`` route per soul
    (rem/mai/ruka/akane/mahiru -- the same five as the Responses routes, read
    off ``RESPONSES_SOULS`` so the set cannot drift and the corrected ticket
    note holds: yua/megumi/emilia do not exist) on the given app, ahead of
    the catch-all. Each request is admitted in the same order as the frozen
    chat catch-all and the Responses routes: Bearer extract (401),
    authenticate (401), resolve_route (404), agent-map check (500), preset
    load (404 unknown preset / 500 broken or missing key), authorize_route
    (403), body read (400). A soul-access-marked body is dispatched to the
    frozen live-loop helper (same as the catch-all: closed door -> 403 with
    zero forward); any other body is parsed with ``parse_chat_request`` (400
    on schema faults), run through the fail-open soul overlay, completed with
    the injected ``backend`` (default ``PresetRoutingBackend()``, non-streaming
    upstream), and rendered with ``to_chat_response`` (``stream:false``) or
    ``iter_chat_sse`` (``stream:true`` -- standard SSE ``text/event-stream``
    ending in ``data: [DONE]``).

    The caller ``model`` string rides through verbatim into the rendered
    reply; upstream always runs the soul preset model (a mismatch is only an
    audit log line, never a refusal). There is no voice assembly and no
    completions<->responses translation anywhere on this path: without voice
    markers the upstream text is returned verbatim. ``registry`` is the live
    ``RegistryProvider`` (read fresh per request); ``loader`` is the
    ``file_preset_loader`` for the pinned presets file. Returns the five
    inserted routes (for introspection only; serving never consults them).
    """

    from fastapi.responses import JSONResponse
    from fastapi.responses import StreamingResponse
    from fastapi.routing import APIRoute

    from src.external_gateway.app import _sa_live_dispatch
    from src.external_gateway.app import _unwrap_reply
    from src.external_gateway.openai_shim import iter_chat_sse
    from src.external_gateway.openai_shim import parse_chat_request
    from src.external_gateway.openai_shim import to_chat_response
    from src.external_gateway.openai_shim import to_error
    from src.external_gateway.routing import SOUL_AGENT_MAP
    from src.interfaces.config import resolve_route
    from src.interfaces.external_auth import extract_bearer
    from src.interfaces.identity import authenticate
    from src.interfaces.identity import authorize_route
    from src.interfaces.schema import InterfaceError
    from src.soul_access import responses_backend as _responses_backend

    CHAT_SOULS = _responses_backend.RESPONSES_SOULS
    PRESET = _responses_backend.RESPONSES_PRESET_NAME
    carrier = backend if backend is not None else PresetRoutingBackend()

    def _make_endpoint(soul):
        async def _chat_endpoint(request: Request):
            req_id = uuid.uuid4().hex
            if request.scope.get("method", "") != "POST":
                _LOGGER.info(
                    "ext soul=%s preset=%s endpoint=chat status=404",
                    soul, PRESET,
                )
                return JSONResponse(
                    status_code=404,
                    content=to_error(404, "route_not_found", "Unknown route."),
                )
            try:
                raw_headers = [
                    (k.decode("latin-1"), v.decode("latin-1"))
                    for k, v in (request.scope.get("headers") or [])
                ]
            except Exception:
                raw_headers = []
            try:
                token, _headers = extract_bearer(raw_headers)
            except InterfaceError:
                _LOGGER.info(
                    "ext soul=%s preset=%s endpoint=chat status=401",
                    soul, PRESET,
                )
                return JSONResponse(
                    status_code=401,
                    content=to_error(401, "unauthorized", "Invalid credentials."),
                )
            try:
                snapshot = registry.current()
                client = authenticate(token, snapshot)
            except InterfaceError:
                _LOGGER.info(
                    "ext soul=%s preset=%s endpoint=chat status=401",
                    soul, PRESET,
                )
                return JSONResponse(
                    status_code=401,
                    content=to_error(401, "unauthorized", "Invalid credentials."),
                )
            except Exception:
                _LOGGER.info(
                    "ext soul=%s preset=%s endpoint=chat status=401",
                    soul, PRESET,
                )
                return JSONResponse(
                    status_code=401,
                    content=to_error(401, "unauthorized", "Invalid credentials."),
                )
            try:
                route = resolve_route(snapshot, soul, PRESET)
            except InterfaceError:
                _LOGGER.info(
                    "ext soul=%s preset=%s endpoint=chat status=404",
                    soul, PRESET,
                )
                return JSONResponse(
                    status_code=404,
                    content=to_error(404, "route_not_found", "Unknown route."),
                )
            if route.agent_id != SOUL_AGENT_MAP[soul]:
                _LOGGER.info(
                    "ext soul=%s preset=%s endpoint=chat status=500",
                    soul, PRESET,
                )
                return JSONResponse(
                    status_code=500,
                    content=to_error(
                        500, "invalid_route", "Invalid gateway route configuration."
                    ),
                )
            try:
                preset_obj = loader(PRESET)
            except InterfaceError as exc:
                if exc.status == 404:
                    _LOGGER.info(
                        "ext soul=%s preset=%s endpoint=chat status=404",
                        soul, PRESET,
                    )
                    return JSONResponse(
                        status_code=404,
                        content=to_error(404, "route_not_found", "Unknown route."),
                    )
                _LOGGER.info(
                    "ext soul=%s preset=%s endpoint=chat status=500",
                    soul, PRESET,
                )
                return JSONResponse(
                    status_code=500,
                    content=to_error(
                        500, "invalid_preset", "Invalid preset configuration."
                    ),
                )
            except Exception:
                _LOGGER.info(
                    "ext soul=%s preset=%s endpoint=chat status=500",
                    soul, PRESET,
                )
                return JSONResponse(
                    status_code=500,
                    content=to_error(
                        500, "invalid_preset", "Invalid preset configuration."
                    ),
                )
            try:
                authorize_route(client, route)
            except InterfaceError:
                _LOGGER.info(
                    "ext soul=%s preset=%s endpoint=chat status=403",
                    soul, PRESET,
                )
                return JSONResponse(
                    status_code=403,
                    content=to_error(403, "forbidden", "Route access is forbidden."),
                )
            try:
                body = await request.json()
            except Exception:
                _LOGGER.info(
                    "ext soul=%s preset=%s endpoint=chat status=400",
                    soul, PRESET,
                )
                return JSONResponse(
                    status_code=400,
                    content=to_error(
                        400, "invalid_request_error", "Invalid request."
                    ),
                )
            # SA-1 soul-access live-loop branch (same as the frozen catch-all):
            # marked bodies ride the live loop (closed door -> 403, zero
            # forward); only marker-free bodies take the Fish chat path below.
            if isinstance(body, dict) and "soul_access_v1" in body:
                return _sa_live_dispatch(
                    body,
                    soul=soul,
                    preset_name=PRESET,
                    endpoint="chat/completions",
                    req_id=req_id,
                    route=route,
                    preset_obj=preset_obj,
                    soul_live_handler=soul_live_handler,
                    client=client,
                )
            try:
                internal = parse_chat_request(body)
            except InterfaceError as exc:
                _LOGGER.info(
                    "ext soul=%s preset=%s endpoint=chat status=400",
                    soul, PRESET,
                )
                return JSONResponse(
                    status_code=exc.status,
                    content=to_error(exc.status, exc.code, exc.message),
                )
            # Fish model passthrough audit: the caller string is echoed in the
            # reply as-is while upstream runs the soul preset model. A
            # mismatch is never a refusal -- this line only, no value logged.
            try:
                _preset_model = getattr(preset_obj, "model", None)
            except Exception:
                _preset_model = None
            if internal.model != _preset_model:
                _LOGGER.info(
                    "ext soul=%s preset=%s endpoint=chat status=model-passthrough",
                    soul, PRESET,
                )
            params = {"temperature": internal.temperature, "max_tokens": internal.max_tokens}
            # Soul OS overlay: fail-open by construction (same as the frozen
            # catch-all). Any overlay fault degrades to the raw parsed input.
            overlay_messages = internal.messages
            try:
                if soul_overlay_fn is not None:
                    overlaid = soul_overlay_fn(internal.messages, params)
                    if overlaid is not None:
                        om, op = overlaid
                        if not isinstance(om, tuple):
                            om = tuple(om)
                        overlay_messages = om
                        params = dict(op)
            except Exception:
                _LOGGER.warning(
                    "ext soul=%s preset=%s endpoint=chat status=overlay-degraded",
                    soul, PRESET,
                    exc_info=True,
                )
                overlay_messages = internal.messages
                params = {"temperature": internal.temperature, "max_tokens": internal.max_tokens}
            try:
                reply = carrier.complete(
                    route, preset_obj, overlay_messages, params,
                    passthrough=internal.passthrough,
                )
            except InterfaceError as exc:
                if isinstance(exc.status, int) and 400 <= exc.status < 500:
                    _LOGGER.info(
                        "ext soul=%s preset=%s endpoint=chat status=%s",
                        soul, PRESET, exc.status,
                    )
                    return JSONResponse(
                        status_code=exc.status,
                        content=to_error(exc.status, exc.code, exc.message),
                    )
                _LOGGER.info(
                    "ext soul=%s preset=%s endpoint=chat status=500",
                    soul, PRESET,
                )
                return JSONResponse(
                    status_code=500,
                    content=to_error(500, "internal", "Internal server error."),
                )
            except Exception:
                _LOGGER.info(
                    "ext soul=%s preset=%s endpoint=chat status=500",
                    soul, PRESET,
                )
                return JSONResponse(
                    status_code=500,
                    content=to_error(500, "internal", "Internal server error."),
                )
            try:
                text, message_extra, usage = _unwrap_reply(reply)
            except InterfaceError:
                _LOGGER.info(
                    "ext soul=%s preset=%s endpoint=chat status=500",
                    soul, PRESET,
                )
                return JSONResponse(
                    status_code=500,
                    content=to_error(500, "internal", "Internal server error."),
                )
            _LOGGER.info(
                "ext soul=%s preset=%s endpoint=chat status=200",
                soul, PRESET,
            )
            if internal.stream:
                return StreamingResponse(
                    iter_chat_sse(
                        text, internal.model,
                        message_extra=message_extra, usage=usage,
                    ),
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
                )
            return JSONResponse(
                status_code=200,
                content=to_chat_response(
                    text, internal.model,
                    message_extra=message_extra, usage=usage,
                ),
            )

        return _chat_endpoint

    mounted = []
    for soul in CHAT_SOULS:
        path = "/%s/%s/v1/chat/completions" % (soul, PRESET)
        route = APIRoute(
            path, endpoint=_make_endpoint(soul),
            methods=["GET", "POST", "PUT", "DELETE", "PATCH"],
        )
        try:
            app.routes.insert(0, route)
        except Exception:
            try:
                app.router.routes.insert(0, route)
            except Exception:
                pass
        mounted.append(route)
    return mounted


#: Business pump (SA-DOOR-MECH-FIX-1 D2): a dedicated daemon thread driving
#: one event loop created at import time. Import time is before the SA-0
#: test fixture hard-blocks ``socket.socket`` (Windows loop construction
#: needs a socketpair-backed self-pipe), and the serving loop hands jobs
#: over with plain ``queue.Queue`` + ``asyncio.sleep`` polling -- never a
#: cross-thread asyncio wakeup (also socket-backed, also hard-blocked).
#: Production uses this identical path: no file reads, no env reads, no
#: port attach, no serving at import (same idiom as the test-side runner).
_BUSINESS_LOOP = asyncio.new_event_loop()
_BUSINESS_JOBS = queue.Queue()


def _business_pump():
    asyncio.set_event_loop(_BUSINESS_LOOP)
    while True:
        coro, out_q = _BUSINESS_JOBS.get()
        try:
            out_q.put((True, _BUSINESS_LOOP.run_until_complete(coro)))
        except BaseException as exc:  # noqa: BLE001 -- report, never die
            out_q.put((False, exc))


_BUSINESS_THREAD = threading.Thread(
    target=_business_pump, name="sa-thin-business", daemon=True
)
_BUSINESS_THREAD.start()


def _is_sa_marked_body(buffered) -> bool:
    """Report whether the buffered HTTP body carries the soul-access marker.

    Pure inspection of the already-buffered ``http.request`` messages: join
    their ``body`` bytes, decode UTF-8, JSON-parse, and check for the
    ``soul_access_v1`` key. Any fault (empty / non-UTF-8 / non-JSON /
    non-dict / marker absent) reads as NOT marked -- the caller falls back
    to the business pump, so a misread can only cost a queue slot, never a
    wrong refusal.
    """
    try:
        raw = b"".join(
            (m.get("body") or b"")
            for m in buffered
            if isinstance(m, dict) and m.get("type") == "http.request"
        )
        if not raw:
            return False
        body = json.loads(raw.decode("utf-8"))
    except (ValueError, TypeError, UnicodeDecodeError, AttributeError):
        return False
    return isinstance(body, dict) and "soul_access_v1" in body


def _isolate_business_asgi(app, *, control=None, reject_app=None,
                           enable_reject_fast_path=True, soul_apps=None):
    """Run business paths on the pump; keep control on the serving loop.

    SA-DOOR-MECH-FIX-1 (thin-side only; frozen ``src/external_gateway/app.py``
    untouched): the gateway calls the soul handler synchronously inside its
    async dispatch, so a slow upstream pins the serving loop and starves
    the loopback control route -- panic-close could not complete during a
    stall. This wrapper keeps the control route (and lifespan / non-HTTP
    scopes) on the serving loop and runs every other HTTP scope on the
    import-time business pump: the request body is buffered on the serving
    loop, the wrapped app runs to completion on the pump thread against
    in-memory channels, and the captured response is replayed on the
    serving loop. A stalled business call then parks the pump thread,
    never the control route -- and no cross-thread asyncio wakeup is ever
    needed, so the SA-0 socket hard-block cannot trip it.

    SA-DOOR-MECH-FIX-2 (closed-door reject fast path): after the body is
    buffered on the serving loop, a closed instance door plus a
    soul-access-marked body is served DIRECTLY by ``reject_app`` on the
    serving loop -- never enqueued behind the single pump. ``reject_app``
    is a second ``create_external_app`` over the SAME provider / preset
    loader: auth (401), routing (404) and the error map are identical, and
    only its soul handler is pinned to refuse (403). Non-SA bodies are
    untouched (still via the pump). ``enable_reject_fast_path=False`` is
    the test-only bypass seam (proves the queue is the blocker: bypassed
    B starves behind A -> RED; reverted -> GREEN).
    """

    # THIN-ROUTING-MULTI-SOUL-1 (additive): when soul_apps ({soul: app})
    # is given, business scopes dispatch on the URL path first segment:
    # /{soul}/... rides that soul app (own persona overlay); the control
    # route rides the default app; any unknown first segment rides the
    # default app so the frozen whitelist answers the 404. None (default)
    # keeps the exact single-app behaviour every existing caller relies on.
    def _target_for(path):
        if not isinstance(soul_apps, dict):
            return app
        if not isinstance(path, str) or path == CONTROL_ENDPOINT:
            return app
        parts = path.split("/")
        soul = parts[1] if len(parts) > 1 else ""
        target = soul_apps.get(soul)
        return target if target is not None else app

    async def _run_on_this_loop(target, t_scope, t_receive, t_send):
        captured: list = []

        async def _mem_send(message):
            captured.append(message)

        await target(t_scope, t_receive, _mem_send)
        for message in captured:
            await t_send(message)

    async def _isolated(scope, receive, send):
        if not isinstance(scope, dict) or scope.get("type") != "http":
            return await app(scope, receive, send)
        if scope.get("path") == CONTROL_ENDPOINT:
            return await app(scope, receive, send)
        buffered = []
        while True:
            message = await receive()
            buffered.append(message)
            if message.get("type") != "http.request" or not message.get(
                "more_body"
            ):
                break
        # FIX-2 fast path: closed door + SA-marked body -> reject_app here,
        # never behind the pump. The door read is a short lock hold (same
        # as the in-handler admission check); the reject run reuses the
        # buffered bytes on THIS loop, so a parked pump slot cannot starve
        # the refusal. Any fault falls through to the pump (fail-queued,
        # never fail-refused).
        if enable_reject_fast_path and reject_app is not None:
            try:
                if control is None:
                    closed = not _THIN_OPEN
                else:
                    with control._door_lock:
                        closed = not control._instance_open
            except Exception:
                closed = False
            if closed and _is_sa_marked_body(buffered):
                replay_fast = iter(buffered)

                async def _fast_receive():
                    try:
                        return next(replay_fast)
                    except StopIteration:
                        await asyncio.Event().wait()

                await _run_on_this_loop(reject_app, scope, _fast_receive, send)
                return
        sent = []
        replay = iter(buffered)

        async def _mem_receive():
            try:
                return next(replay)
            except StopIteration:
                await asyncio.Event().wait()

        async def _mem_send(message):
            sent.append(message)

        out_q = queue.Queue(maxsize=1)
        target = _target_for(scope.get("path"))
        _BUSINESS_JOBS.put((target(scope, _mem_receive, _mem_send), out_q))
        while True:
            try:
                ok, value = out_q.get_nowait()
            except queue.Empty:
                await asyncio.sleep(0.005)
                continue
            break
        if not ok:
            raise value
        for message in sent:
            await send(message)

    _isolated.__wrapped__ = app
    # Route-introspection passthrough: the wrapper is a plain ASGI function,
    # but registration proofs (T15) read ``app.routes`` off the built app.
    # Mirror the wrapped Starlette app's routing surface read-only; the
    # serving path itself never consults these attributes.
    _isolated.routes = app.routes
    _isolated.router = app.router
    return _isolated


def is_thin_open() -> bool:
    """Report the instance door state (always False in this ticket)."""
    return _THIN_OPEN


def build_thin_closed_handler(*, release_path=None, _forwarder=None, control=None):
    """Build the closed-only soul-access handler for this instance.

    The door refuses FIRST (403, zero forward) before the shared release
    gate, the upstream POST, or any memory seam is touched. ``release_path``
    selects the forwarder the door guards (default: the pinned production
    file); the door itself never consults it while closed. ``_forwarder``
    is a test-only seam (counting stand-in); production always builds the
    real thin forwarder (which still independently checks the release file
    per request, so the entry is doubly closed).

    SA-DOOR-MECH-1: when ``control`` (a ``ThinControl``) is given, the
    instance door is that controller's instance-owned flag, consulted under
    the shared door lock; a closed instance door refuses 403 with zero
    forward, and an open one delegates to the forwarder (which still
    hot-reads the shared gate itself). When ``control`` is ``None`` the
    legacy process constant ``_THIN_OPEN`` (always False) decides.
    """
    forwarder = _forwarder
    if forwarder is None:
        target = release_path if release_path is not None else str(_sa_wiring.RELEASE_FILE)
        forwarder = _sa_wiring.build_thin_forwarder(release_path=target)

    if control is None:
        def _handle(envelope, *, route=None, preset=None):
            if not _THIN_OPEN:
                raise _sa_bridge.LiveRefused(403, "forbidden", _CLOSED_MESSAGE)
            return forwarder(envelope, route=route, preset=preset)
    else:
        # SA-DOOR-MECH-FIX-1: the door lock guards ONLY the admission check
        # and the state flags. The forwarder runs AFTER the lock is released,
        # so a slow upstream parks the calling worker, never a re-close:
        # panic-close (instance + shared, same lock) always gets the lock.
        def _handle(envelope, *, route=None, preset=None):
            with control._door_lock:
                admitted = control._instance_open
            if not admitted:
                raise _sa_bridge.LiveRefused(403, "forbidden", _CLOSED_MESSAGE)
            return forwarder(envelope, route=route, preset=preset)

    return _handle


def _read_pinned(path, *, expected_sha256) -> tuple[bytes, object]:
    """Read a config file and pin it to the expected content hash.

    Returns ``(raw_bytes, parsed_json)``. Any fault (missing/unreadable/
    unparsable/hash drift) raises ``ValueError`` -- the caller maps every
    fault to the single fixed refusal copy.
    """
    try:
        raw = Path(path).read_bytes()
    except (OSError, ValueError):
        raise ValueError("unreadable")
    if not pin_hash_matches(raw, expected_sha256):
        raise ValueError("hash drift")
    raw = raw.replace(b"\r\n", b"\n")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, TypeError, UnicodeDecodeError):
        raise ValueError("bad json")
    return (raw, parsed)


def _is_loopback_free(_socket_factory=None) -> bool:
    """Probe whether ``THIN_HOST:THIN_PORT`` is free (bind then release).

    ``_socket_factory`` defaults to ``socket.socket``; tests inject a fake
    (raising ``OSError`` = occupied, dummy = free) so no test ever binds a
    real port. Any ``OSError`` means occupied.
    """
    factory = _socket_factory if _socket_factory is not None else socket.socket
    try:
        probe = factory()
    except OSError:
        return False
    try:
        probe.bind((THIN_HOST, THIN_PORT))
        return True
    except OSError:
        return False
    finally:
        try:
            probe.close()
        except Exception:
            pass


def preflight(registry_path, presets_path, *, _socket_factory=None) -> int:
    """Fail-closed startup checks. Returns 0 (go) or 2 (refuse).

    Pure orchestration over reads + one bind probe; never serves, never
    writes, never touches the network beyond the loopback probe.
    """
    try:
        registry_raw, registry_parsed = _read_pinned(
            registry_path, expected_sha256=REGISTRY_SHA256
        )
    except ValueError:
        return 2
    try:
        if "do-not-deploy" in registry_raw.decode("utf-8"):
            return 2
    except (ValueError, UnicodeDecodeError):
        return 2
    try:
        RegistryProvider(registry_parsed)
    except Exception:
        return 2
    try:
        _read_pinned(presets_path, expected_sha256=PRESETS_SHA256)
    except ValueError:
        return 2
    if not _is_loopback_free(_socket_factory):
        return 2
    return 0


#: Persona source (THIN-OVERLAY-REM-1, generalized MULTI-SOUL-1): the
#: project-root persona file per soul (personas/agent_{soul}.md), read
#: UTF-8 and cached per path. Fail-open: any read fault reads as missing
#: and the overlay degrades to the raw parsed input.
def _persona_default_path(soul):
    # Default persona file for a soul; reading validates it (fail-open
    # None on any fault, never a 500).
    return _REPO_ROOT / "personas" / ("agent_%s.md" % soul)

_REM_PERSONA_DEFAULT = _REPO_ROOT / "personas" / "agent_rem.md"

#: Persona text cache keyed by the resolved path string.
_PERSONA_CACHE: dict = {}

#: Back-compat alias: the legacy Rem-only cache name shares the same dict.
_REM_PERSONA_CACHE = _PERSONA_CACHE


def _load_persona_text(soul, persona_path=None):
    # Read one soul persona file (UTF-8, cached). None on any fault.
    # A missing / unreadable / empty file is logged (ERROR, err type only --
    # no path, no content) and reads as None, so the overlay returns None and
    # the gateway falls back to the raw parsed input through the existing
    # overlay-degraded path. soul selects the default file
    # (personas/agent_{soul}.md); an explicit persona_path overrides it.
    if persona_path is None:
        path = _persona_default_path(soul)
    else:
        path = Path(persona_path)
    key = str(path)
    if key in _PERSONA_CACHE:
        return _PERSONA_CACHE[key]
    try:
        text = Path(path).read_text(encoding="utf-8")
    except Exception as exc:
        _LOGGER.error(
            "ext soul=%s status=overlay-persona-unreadable err=%s",
            soul,
            type(exc).__name__,
        )
        return None
    if not isinstance(text, str) or not text:
        _LOGGER.error(
            "ext soul=%s status=overlay-persona-unreadable err=empty", soul
        )
        return None
    _PERSONA_CACHE[key] = text
    return text


def _load_rem_persona_text(persona_path=None):
    """Read the Rem persona file (UTF-8, cached). None on any fault.

    A missing / unreadable / empty file is logged (ERROR, err type only --
    no path, no content) and reads as None, so the overlay returns None and
    the gateway falls back to the raw parsed input through the existing
    overlay-degraded path.
    """
    return _load_persona_text("rem", persona_path)


def build_soul_overlay(soul, persona_path=None):
    # Build the thin soul overlay for one soul (MULTI-SOUL-1, fail-open).
    # The returned soul_overlay_fn(messages, params) injects the full
    # personas/agent_{soul}.md text as the leading system message: when the
    # first message is already system its content is prefixed (persona +
    # blank line + original), otherwise a new system message is inserted at
    # the front. Success logs overlay-applied; any fault returns None so
    # the gateway falls back to the raw parsed input (the existing
    # overlay-degraded path, never a 500).
    def _overlay(messages, params):
        try:
            text = _load_persona_text(soul, persona_path)
            if not text:
                return None
            msgs = tuple(messages)
            if msgs and msgs[0].role == "system" and isinstance(msgs[0].content, str):
                head = ChatMessage(
                    role="system",
                    content=text + "\n\n" + msgs[0].content,
                    extras=dict(msgs[0].extras),
                )
                overlaid = (head,) + msgs[1:]
            else:
                overlaid = (ChatMessage(role="system", content=text, extras={}),) + msgs
            _LOGGER.info(
                "ext soul=%s status=overlay-applied prompt_chars=%d req_msgs=%d",
                soul,
                len(text),
                len(msgs),
            )
            return (overlaid, params)
        except Exception:
            return None

    return _overlay


def build_rem_soul_overlay(persona_path=None):
    """Build the thin Rem soul overlay (THIN-OVERLAY-REM-1, fail-open).

    The returned ``soul_overlay_fn(messages, params)`` injects the full
    ``personas/agent_rem.md`` text as the leading system message: when the
    first message is already ``system`` its content is prefixed (persona +
    blank line + original), otherwise a new system message is inserted at
    the front. Success logs ``overlay-applied``; any fault returns None so
    the gateway falls back to the raw parsed input (the existing
    overlay-degraded path, never a 500).
    """
    return build_soul_overlay("rem", persona_path)


def build_thin_app(registry_path, presets_path, *, release_path=None, _forwarder=None, control=None,
                   enable_reject_fast_path=True, soul_overlay_fn=None):
    """Assemble the thin ASGI app (no carrier change, no serving).

    Auth / routing / preset loading are the production objects; the only
    thin-specific pieces are the closed-only instance-door handler and the
    optional loopback-only control route (``control`` is a ``ThinControl``;
    ``None`` keeps the app exactly as before).

    FIX-2: builds a second app (``reject_app``) over the SAME provider /
    preset loader with ONLY the soul handler pinned to refuse. The serving
    wrapper serves closed-door SA-marked bodies through it directly, so a
    parked pump slot cannot starve a new refusal. ``_forwarder`` (test
    seam) feeds BOTH apps: the main handler and the reject handler refuse
    before touching it while closed, so the upstream count is identical.
    """
    with open(registry_path, encoding="utf-8") as fh:
        registry = RegistryProvider(json.load(fh))
    loader = file_preset_loader(presets_path)
    # MULTI-SOUL-1: per-soul overlays ride their own apps so standard
    # (marker-free) requests carry the right persona upstream. Explicit
    # injection (tests) wins for every soul; defaults are the project-root
    # personas/agent_{soul}.md files. Fail-open: any overlay fault degrades
    # to the raw parsed input (gateway overlay-degraded path, never a 500).
    def _overlay_for(soul):
        if callable(soul_overlay_fn):
            return soul_overlay_fn
        return build_soul_overlay(soul)

    overlay_rem = _overlay_for("rem")
    overlay_mai = _overlay_for("mai")
    overlay_ruka = _overlay_for("ruka")
    overlay_akane = _overlay_for("akane")
    overlay_mahiru = _overlay_for("mahiru")
    # FIX-2 reject handler: the legacy constant-closed handler (control=None
    # -> ``_THIN_OPEN`` False -> always 403, zero forward). Built through
    # the SAME ``build_thin_closed_handler`` seam the door-removal mutation
    # patches, so that mutant still admits (RED) instead of being masked by
    # the fast path.
    backend_reject = PresetRoutingBackend()
    handler_reject = build_thin_closed_handler(
        release_path=release_path, _forwarder=_forwarder, control=None
    )
    reject_app = create_external_app(
        registry,
        loader,
        backend_reject,
        soul_live_handler=handler_reject,
        soul_overlay_fn=overlay_rem,
    )
    backend_rem = PresetRoutingBackend()
    handler_rem = build_thin_closed_handler(
        release_path=release_path, _forwarder=_forwarder, control=control
    )
    app_rem = create_external_app(
        registry,
        loader,
        backend_rem,
        soul_live_handler=handler_rem,
        soul_overlay_fn=overlay_rem,
    )
    backend_mai = PresetRoutingBackend()
    handler_mai = build_thin_closed_handler(
        release_path=release_path, _forwarder=_forwarder, control=control
    )
    app_mai = create_external_app(
        registry,
        loader,
        backend_mai,
        soul_live_handler=handler_mai,
        soul_overlay_fn=overlay_mai,
    )
    backend_ruka = PresetRoutingBackend()
    handler_ruka = build_thin_closed_handler(
        release_path=release_path, _forwarder=_forwarder, control=control
    )
    app_ruka = create_external_app(
        registry,
        loader,
        backend_ruka,
        soul_live_handler=handler_ruka,
        soul_overlay_fn=overlay_ruka,
    )
    backend_akane = PresetRoutingBackend()
    handler_akane = build_thin_closed_handler(
        release_path=release_path, _forwarder=_forwarder, control=control
    )
    app_akane = create_external_app(
        registry,
        loader,
        backend_akane,
        soul_live_handler=handler_akane,
        soul_overlay_fn=overlay_akane,
    )
    backend_mahiru = PresetRoutingBackend()
    handler_mahiru = build_thin_closed_handler(
        release_path=release_path, _forwarder=_forwarder, control=control
    )
    app_mahiru = create_external_app(
        registry,
        loader,
        backend_mahiru,
        soul_live_handler=handler_mahiru,
        soul_overlay_fn=overlay_mahiru,
    )
    app = app_rem
    # SA-RESPONSES-NATIVE-1: native Responses routes ride every soul app
    # (first-segment dispatch sends /{soul}/... to its own app, so each of
    # the five apps carries all five exact paths; the frozen chat catch-all
    # is untouched and still answers everything else).
    # SA-THIN-CHAT-1: exact Fish chat routes ride every soul app the same
    # way. The per-app carrier / closed handler / persona overlay are passed
    # in so the explicit route answers identically to the catch-all it
    # shadows -- including the SA-marker live-loop branch and the fail-open
    # overlay.
    for _soul_app, _backend, _handler, _overlay in (
        (app_rem, backend_rem, handler_rem, overlay_rem),
        (app_mai, backend_mai, handler_mai, overlay_mai),
        (app_ruka, backend_ruka, handler_ruka, overlay_ruka),
        (app_akane, backend_akane, handler_akane, overlay_akane),
        (app_mahiru, backend_mahiru, handler_mahiru, overlay_mahiru),
    ):
        mount_responses_route(_soul_app, registry, loader)
        mount_chat_completions_route(
            _soul_app, registry, loader, backend=_backend,
            soul_live_handler=_handler, soul_overlay_fn=_overlay,
        )
    if control is not None:
        control.attach(
            provider=registry,
            registry_path=str(registry_path),
            presets_path=str(presets_path),
            release_path=(str(release_path) if release_path is not None else None),
        )
        mount_control_route(app, control)
    # SA-DOOR-MECH-FIX-1: business on the pump thread, control on this loop.
    # FIX-2: closed-door SA bodies refuse on this loop via reject_app.
    # MULTI-SOUL-1: rem/mai/ruka/akane/mahiru ride per-soul apps (own
    # persona overlay); control + unknown paths ride the default (rem) app.
    return _isolate_business_asgi(
        app,
        control=control,
        reject_app=reject_app,
        enable_reject_fast_path=enable_reject_fast_path,
        soul_apps={
            "rem": app_rem,
            "mai": app_mai,
            "ruka": app_ruka,
            "akane": app_akane,
            "mahiru": app_mahiru,
        },
    )


def build_parser() -> argparse.ArgumentParser:
    """CLI shape: registry + presets paths only (host/port are pinned)."""
    parser = argparse.ArgumentParser(
        description="Serve the SA thin entry on loopback 127.0.0.1:18765 (closed-only)."
    )
    parser.add_argument(
        "--registry",
        default=str(REGISTRY_DEFAULT),
        help="Registry JSON file (default: %(default)s; content must match the pinned hash).",
    )
    parser.add_argument(
        "--presets",
        default=str(PRESETS_DEFAULT),
        help="Preset JSON file (default: %(default)s; content must match the pinned hash).",
    )
    parser.add_argument(
        "--control-file",
        default=CONTROL_FILE_DEFAULT,
        help="Control-file path for the loopback shutdown token "
        "(default: %(default)s; token is never logged).",
    )
    parser.add_argument(
        "--control",
        choices=("close", "install", "ready", "open", "panic-close"),
        default=None,
        help="Send one door command to the running thin entry over "
        "loopback and exit (no bind, no serve; fixed endpoint, zero retry; "
        "success exits 0, lost contact or write failure exits 2).",
    )
    return parser


def _refuse() -> int:
    print(_STARTUP_REFUSAL, file=sys.stderr)
    return 2


#: Door commands the ``--control`` client may send (server side accepts the
#: same set; ``shutdown`` / ``status`` stay server-side only).
CONTROL_COMMANDS = ("close", "install", "ready", "open", "panic-close")


def _run_control_command(command, control_file, *, _connect=None) -> int:
    """Send one door command to the running entry; return the exit code.

    Runs BEFORE any preflight / bind / serve work in ``main()``. Reads the
    existing control file (run_id + token + endpoint), POSTs once to the
    fixed loopback endpoint (zero retry), and exits 0 only on a 200 reply.
    Lost contact, an unreadable control file, or a write failure exits 2
    and never claims a re-close. ``_connect`` is a test-only
    ``HTTPConnection`` factory seam (default: the real one, loopback-only).
    """
    try:
        filed = json.loads(Path(control_file).read_text(encoding="utf-8"))
        run_id = filed.get("run_id")
        token = filed.get("token")
        endpoint = filed.get("endpoint", CONTROL_ENDPOINT)
    except Exception:
        print("sa thin control: unreadable control file.", file=sys.stderr)
        return 2
    if (
        endpoint != CONTROL_ENDPOINT
        or not isinstance(run_id, str)
        or not run_id
        or not isinstance(token, str)
        or not token
    ):
        print("sa thin control: control file refused.", file=sys.stderr)
        return 2
    body = json.dumps({"token": token, "command": command, "run_id": run_id})
    factory = _connect if _connect is not None else http.client.HTTPConnection
    try:
        conn = factory(THIN_HOST, THIN_PORT, timeout=5)
        conn.request(
            "POST",
            CONTROL_ENDPOINT,
            body=body,
            headers={
                "Content-Type": "application/json",
                "Content-Length": str(len(body.encode("utf-8"))),
            },
        )
        response = conn.getresponse()
        status = response.status
        response.read()
    except Exception:
        print(
            "sa thin control: %s failed (no contact)." % command,
            file=sys.stderr,
        )
        return 2
    if status == 200:
        print("sa thin control: %s ok." % command)
        return 0
    print(
        "sa thin control: %s refused (status %d)." % (command, status),
        file=sys.stderr,
    )
    return 2


def main(argv=None) -> int:
    """Parse, preflight, announce, serve. Returns process exit code."""
    args = build_parser().parse_args(argv)
    if args.control is not None:
        return _run_control_command(args.control, args.control_file)
    if preflight(args.registry, args.presets) != 0:
        return _refuse()
    control = ThinControl(control_path=args.control_file)
    control.write_control_file()
    app = build_thin_app(
        args.registry,
        args.presets,
        release_path=str(_sa_wiring.RELEASE_FILE),
        control=control,
    )
    # run_id is reconciliation inventory (the token itself is never printed).
    print(
        "sa thin entry on %s:%s (closed, loopback-only) run_id=%s control=%s"
        % (THIN_HOST, THIN_PORT, control.run_id, CONTROL_ENDPOINT),
        flush=True,
    )
    # SA-THIN-SHUTDOWN-FIX: serve via an explicit Server instance injected
    # into the controller, so a verified shutdown POST flips
    # ``should_exit`` and the serving loop returns: the process ends
    # normally (exit 0) and the loopback bind is released. Previously
    # ``uvicorn.run(...)`` owned an unreachable Server: shutdown drained
    # and closed the (here ``None``) listener but the loop never exited,
    # so the process -- and :18765 -- stayed alive.
    config = uvicorn.Config(
        app, host=THIN_HOST, port=THIN_PORT, reload=False, log_level="info"
    )
    server = uvicorn.Server(config)
    control.attach_server(server)
    server.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
