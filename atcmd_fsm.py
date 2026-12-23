#!/usr/bin/env python3
"""atcmd_fsm — a modem that answers AT commands from a state machine.

For teams who need to test their AT sequence without a modem on the desk, and
for CI jobs that need the error paths a real modem returns — not just the
happy one. The model refuses commands that are out of order, and refuses them
with the numeric cause a real device gives (3GPP TS 27.007 `+CME ERROR`),
because "ERROR" on its own sends the reader looking for the wrong bug.

Two ways to use it:

    serve   expose a virtual serial port (pty) or a TCP socket; any terminal
            program or test harness can talk to it like a real modem
    exec    run a sequence of commands offline and print the transcript

Standard library only. The pty mode needs a Unix-like system; `exec` and the
TCP mode run anywhere.

Exit codes: 0 = all commands answered OK, 1 = one answered with an error,
2 = could not start serving.
"""

from __future__ import annotations

import argparse
import os
import select
import socket
import sys
from dataclasses import dataclass, field
from enum import Enum

EOL = "\r\n"
MAX_CMD = 1024

# 3GPP TS 27.007 +CME ERROR causes this model can return. Only the ones the
# state machine actually needs — a table of every code would be noise.
CME_OPERATION_NOT_ALLOWED = 3
CME_SIM_NOT_INSERTED = 10
CME_SIM_PIN_REQUIRED = 11
CME_INCORRECT_PASSWORD = 16
CME_NO_NETWORK_SERVICE = 30

CME_MEANING = {
    3: "operation not allowed",
    10: "SIM not inserted",
    11: "SIM PIN required",
    16: "incorrect password",
    30: "no network service",
}


# --------------------------------------------------------------------------
# protocol
# --------------------------------------------------------------------------

class State(Enum):
    """Where the modem is. Every command is checked against this first.

    OFFLINE    powered down, or powered up with no usable SIM
    SIM_READY  powered, SIM unlocked, not yet registered
    REGISTERED on the network
    DATA       attached, with an IP
    """
    OFFLINE = "offline"
    SIM_READY = "sim_ready"
    REGISTERED = "registered"
    DATA = "data"


@dataclass
class Response:
    """What goes back over the wire.

    `lines` are the informational lines (prefixed with + or not, as the
    command defines); `final` is the terminating result code. A response is
    `OK`/`ERROR`/`+CME ERROR: n` and nothing else — that third form is what
    separates "the modem understood you and refused" from "the modem did not
    understand you".
    """
    lines: list[str] = field(default_factory=list)
    final: str = "OK"

    def render(self) -> str:
        body = "".join(f"{EOL}{line}" for line in self.lines)
        return f"{body}{EOL}{self.final}{EOL}"

    @property
    def ok(self) -> bool:
        return self.final == "OK"

    @property
    def cme_code(self) -> int | None:
        if self.final.startswith("+CME ERROR:"):
            try:
                return int(self.final.split(":", 1)[1].strip())
            except ValueError:
                return None
        return None


def cme(code: int) -> Response:
    return Response([], f"+CME ERROR: {code}")


def error() -> Response:
    return Response([], "ERROR")


# --------------------------------------------------------------------------
# model
# --------------------------------------------------------------------------

class Modem:
    """A GSM/LTE modem with just enough behaviour to be worth testing against."""

    SIMPLE = {
        "AT": [],
        "ATE0": [],
        "ATE1": [],
        "AT&F": [],
        "ATI": ["LabModem LM1000", "Revision: 1.0.4"],
        "AT+CGMI": ["LabModem"],
        "AT+CGMM": ["LM1000"],
        "AT+CGMR": ["1.0.4"],
        "AT+CGSN": ["356938035643809"],
        "AT+CIMI": ["460001234567890"],
    }

    PREFIXES = [
        ("AT+CGDCONT", "_cgdcont"),
        ("AT+CGPADDR", "_cgpaddr"),
        ("AT+CGACT", "_cgact"),
        ("AT+CFUN", "_cfun"),
        ("AT+CPIN", "_cpin"),
        ("AT+CSQ", "_csq"),
        ("AT+CREG", "_creg"),
        ("AT+COPS", "_cops"),
        ("AT+CGREG", "_creg"),
        ("ATD", "_dial"),
        ("ATH", "_hangup"),
        ("ATO", "_ato"),
        ("AT", "_at"),
    ]

    def __init__(self, sim_present: bool = True, pin: str = "1234",
                 locked: bool = True, operator: str = "LabNet",
                 signal: int = 18, ip: str = "10.64.1.7"):
        self.sim_present = sim_present
        self.pin = pin
        self.pin_ok = not locked
        self.operator = operator
        self.signal = signal
        self.ip = ip
        self.powered = False
        self.echo = True
        self.registered_report = 0
        self.apn = ""
        self.state = State.OFFLINE

    # -- helpers ---------------------------------------------------------

    def _sim_usable(self) -> bool:
        return self.sim_present and self.pin_ok

    def _in_call(self) -> bool:
        return False

    def transcript_state(self) -> str:
        return self.state.value

    # -- dispatcher ------------------------------------------------------

    def execute(self, line: str) -> Response:
        cmd = line.strip("\r\n").strip()
        if not cmd:
            return Response()
        if len(cmd) > MAX_CMD:
            # A real device truncates or rejects; rejecting is the honest
            # choice, and it keeps a runaway writer from filling the buffer.
            return error()
        up = cmd.upper()

        if up in self.SIMPLE:
            return Response(list(self.SIMPLE[up]))

        for prefix, method in self.PREFIXES:
            if up.startswith(prefix):
                arg = cmd[len(prefix):].strip()
                # One place decides what "the argument" is: `=x` becomes `x`,
                # and both `?` and no argument at all mean "report the
                # current value", which is what a real modem does. Handlers
                # then never have to agree on any of this.
                if arg.startswith("="):
                    arg = arg[1:].strip()
                if not arg:
                    arg = "?"
                return getattr(self, method)(arg)
        return error()

    # -- power and SIM ---------------------------------------------------

    def _at(self, arg: str) -> Response:
        # "AT" exact already handled; anything else starting with AT that we
        # do not recognise is a command the modem does not have.
        return error()

    def _ato(self, arg: str) -> Response:
        return Response()

    def _cfun(self, arg: str) -> Response:
        if arg == "?":
            return Response([f"+CFUN: {1 if self.powered else 0}"])
        if arg in ("0", "4"):
            self.powered = False
            self.state = State.OFFLINE
            return Response()
        if arg == "1":
            self.powered = True
            self.state = State.SIM_READY if self._sim_usable() else State.OFFLINE
            return Response()
        return cme(CME_OPERATION_NOT_ALLOWED)

    def _cpin(self, arg: str) -> Response:
        if arg == "?":
            if not self.sim_present:
                return cme(CME_SIM_NOT_INSERTED)
            return Response(["+CPIN: READY" if self.pin_ok else "+CPIN: SIM PIN"])
        if not self.sim_present:
            return cme(CME_SIM_NOT_INSERTED)
        if not self.powered:
            return cme(CME_OPERATION_NOT_ALLOWED)
        if arg == self.pin:
            self.pin_ok = True
            if self.state == State.OFFLINE:
                self.state = State.SIM_READY
            return Response()
        return cme(CME_INCORRECT_PASSWORD)

    # -- network ---------------------------------------------------------

    def _cops(self, arg: str) -> Response:
        if arg == "?":
            if self.state in (State.REGISTERED, State.DATA):
                return Response([f'+COPS: 0,0,"{self.operator}",7'])
            return Response(["+COPS: 0"])
        if arg in ("0", "0,0"):
            if self.state not in (State.SIM_READY, State.REGISTERED, State.DATA):
                return cme(CME_OPERATION_NOT_ALLOWED)
            if self.state == State.SIM_READY:
                self.state = State.REGISTERED
            return Response()
        return cme(CME_OPERATION_NOT_ALLOWED)

    def _creg(self, arg: str) -> Response:
        if arg == "?":
            stat = 1 if self.state in (State.REGISTERED, State.DATA) else 2
            return Response([f"+CREG: {self.registered_report},{stat}"])
        if arg in ("1", "2", "0"):
            self.registered_report = int(arg)
            return Response()
        return cme(CME_OPERATION_NOT_ALLOWED)

    def _csq(self, arg: str) -> Response:
        if arg != "?":
            return cme(CME_OPERATION_NOT_ALLOWED)
        if self.state == State.OFFLINE:
            return cme(CME_OPERATION_NOT_ALLOWED)
        return Response([f"+CSQ: {self.signal},99"])

    # -- data ------------------------------------------------------------

    def _cgdcont(self, arg: str) -> Response:
        if arg == "?":
            return Response([f'+CGDCONT: 1,"IP","{self.apn}","0.0.0.0",0,0'])
        if self.state == State.OFFLINE:
            return cme(CME_OPERATION_NOT_ALLOWED)
        # AT+CGDCONT=1,"IP","apn"
        parts = [p.strip().strip('"') for p in arg.split(",")]
        if len(parts) < 3 or not parts[2]:
            return cme(CME_OPERATION_NOT_ALLOWED)
        self.apn = parts[2]
        return Response()

    def _cgact(self, arg: str) -> Response:
        if arg == "?":
            state = 1 if self.state == State.DATA else 0
            return Response([f"+CGACT: 1,{state}"])
        parts = arg.split(",")
        if len(parts) != 2:
            return cme(CME_OPERATION_NOT_ALLOWED)
        want, cid = parts[0].strip(), parts[1].strip()
        if cid != "1":
            return cme(CME_OPERATION_NOT_ALLOWED)
        if want == "1":
            if self.state not in (State.REGISTERED, State.DATA):
                # The single most common mistake: activating a PDP context
                # before the modem is registered. A real modem answers +CME
                # ERROR: 30 here, not ERROR.
                return cme(CME_NO_NETWORK_SERVICE)
            self.state = State.DATA
            return Response()
        self.state = State.REGISTERED
        return Response()

    def _cgpaddr(self, arg: str) -> Response:
        if arg != "?":
            return cme(CME_OPERATION_NOT_ALLOWED)
        if self.state != State.DATA:
            return cme(CME_NO_NETWORK_SERVICE)
        return Response([f'+CGPADDR: 1,"{self.ip}"'])

    # -- voice -----------------------------------------------------------

    def _dial(self, arg: str) -> Response:
        number = arg.strip().rstrip(";")
        if not number:
            return cme(CME_OPERATION_NOT_ALLOWED)
        if self.state not in (State.REGISTERED, State.DATA):
            return cme(CME_NO_NETWORK_SERVICE)
        return Response()

    def _hangup(self, arg: str) -> Response:
        return Response()


# --------------------------------------------------------------------------
# transports
# --------------------------------------------------------------------------

def _serve_loop(modem: Modem, read, write, quiet: bool, on_ready=None) -> int:
    """Read lines, answer them, repeat. `read` returns bytes or None."""
    buffer = ""
    try:
        while True:
            chunk = read()
            if chunk is None:
                continue
            if chunk == b"":
                return 0
            buffer += chunk.decode("utf-8", "replace")
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                response = modem.execute(line)
                write(response.render().encode("utf-8"))
                if not quiet:
                    print(f"  <- {line.strip()!r}  ->  {response.final}", flush=True)
    except KeyboardInterrupt:
        print("\nstopped", flush=True)
        return 0


def serve_pty(modem: Modem, quiet: bool = False) -> int:
    try:
        master, slave = os.openpty()
    except (AttributeError, OSError) as exc:
        print(f"atcmd_fsm: this platform cannot open a pty ({exc}); "
              f"use `serve --tcp` or `exec` instead", file=sys.stderr)
        return 2
    name = os.ttyname(slave)
    # Make the port behave like a serial line rather than an interactive
    # terminal: no echo (otherwise the client reads back what it just sent)
    # and no output post-processing (which would rewrite the \r\n the AT
    # protocol depends on).
    try:
        import termios
        attrs = termios.tcgetattr(slave)
        # Input:  ICRNL would rewrite \r as \n coming from the client.
        # Output: OPOST would rewrite the \r\n the AT protocol depends on.
        # Local:  ECHO would send the client its own command back, and
        #         ECHONL echoes a bare newline even with ECHO off.
        attrs[0] &= ~(termios.ICRNL | termios.INLCR)
        attrs[1] &= ~termios.OPOST
        attrs[3] &= ~(termios.ECHO | termios.ECHONL)
        termios.tcsetattr(slave, termios.TCSANOW, attrs)
    except (ImportError, OSError):
        pass
    print(f"modem listening on {name}", flush=True)
    print(f"connect with: screen {name} 9600   (or: picocom -b 9600 {name})", flush=True)
    print("Ctrl-C to stop.", flush=True)

    def read():
        ready, _, _ = select.select([master], [], [], 1.0)
        if not ready:
            return None
        return os.read(master, 4096)

    def write(data: bytes):
        os.write(master, data)

    return _serve_loop(modem, read, write, quiet)


def serve_tcp(modem: Modem, port: int, quiet: bool = False) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind(("127.0.0.1", port))
        except OSError as exc:
            print(f"atcmd_fsm: cannot bind port {port} ({exc})", file=sys.stderr)
            return 2
        listener.listen(1)
        bound = listener.getsockname()[1]
        print(f"modem listening on tcp 127.0.0.1:{bound}", flush=True)
        conn, addr = listener.accept()
        print(f"client connected from {addr[0]}:{addr[1]}", flush=True)
        with conn:
            def read():
                ready, _, _ = select.select([conn], [], [], 1.0)
                if not ready:
                    return None
                return conn.recv(4096)

            def write(data: bytes):
                conn.sendall(data)

            return _serve_loop(modem, read, write, quiet)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def cmd_exec(args) -> int:
    modem = Modem(sim_present=not args.no_sim, locked=not args.unlocked)
    refused: list[tuple[str, Response]] = []
    for command in args.commands:
        response = modem.execute(command)
        print(f"> {command}")
        for line in response.lines:
            print(f"  {line}")
        print(f"  {response.final}")
        if not response.ok:
            refused.append((command, response))
        print()
    print(f"state: {modem.transcript_state()}   ({len(refused)} command(s) refused)")

    if args.explain and refused:
        print()
        for command, response in refused:
            code = response.cme_code
            if code is not None:
                meaning = CME_MEANING.get(code, "unknown cause")
                print(f"  {command}  ->  +CME ERROR {code}: {meaning}")
            else:
                print(f"  {command}  ->  ERROR (the modem did not recognise this command)")
    return 1 if refused else 0


def cmd_serve(args) -> int:
    modem = Modem(sim_present=not args.no_sim, locked=not args.unlocked)
    if args.tcp:
        return serve_tcp(modem, args.tcp, quiet=args.quiet)
    return serve_pty(modem, quiet=args.quiet)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="A modem that answers AT commands from a state machine.")
    ap.add_argument("--no-sim", action="store_true", help="start with no SIM inserted")
    ap.add_argument("--unlocked", action="store_true", help="start with the SIM already unlocked")
    sub = ap.add_subparsers(dest="mode", required=True)

    p_exec = sub.add_parser("exec", help="run a sequence of commands and print the transcript")
    p_exec.add_argument("commands", nargs="+", help="AT commands, in order")
    p_exec.add_argument("--explain", action="store_true",
                        help="print what each +CME ERROR code means")
    p_exec.set_defaults(func=cmd_exec)

    p_serve = sub.add_parser("serve", help="expose the modem on a pty or a TCP port")
    p_serve.add_argument("--tcp", type=int, metavar="PORT",
                         help="listen on 127.0.0.1:PORT instead of opening a pty")
    p_serve.add_argument("--quiet", action="store_true", help="do not echo the exchange")
    p_serve.set_defaults(func=cmd_serve)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
