# atcmd_fsm

A modem that answers AT commands from a state machine.

Firmware and app teams write AT sequences that only fail on the bench. CI
jobs that test them either need a modem plugged in — so they do not run —
or they mock the serial port and return `OK` to everything, which tests
nothing. This is the third option: a modem model that refuses commands that
are out of order, and refuses them with the numeric cause a real device
gives.

That distinction is the whole point. A real modem answers `+CME ERROR: 30`
("no network service") when you activate a PDP context before registering,
and `ERROR` only when it does not recognise the command at all. A mock that
returns `OK` teaches your test suite to pass against hardware that will
never work; a mock that returns `ERROR` everywhere sends you looking for a
syntax bug in a sequence that has none.

Standard library only. pty mode needs a Unix-like system; `exec` and TCP
mode run anywhere.

## Two ways to run it

```
$ python3 atcmd_fsm.py exec "AT+CFUN=1" "AT+CPIN=1234" "AT+COPS=0" "AT+CGACT=1,1"
> AT+CFUN=1
  OK

> AT+CPIN=1234
  OK

> AT+COPS=0
  OK

> AT+CGACT=1,1
  OK

state: data   (0 command(s) refused)
```

or, as a serial port any terminal program can talk to:

```
$ python3 atcmd_fsm.py serve
modem listening on /dev/pts/6
connect with: screen /dev/pts/6 9600   (or: picocom -b 9600 /dev/pts/6)
Ctrl-C to stop.
```

A client opened `/dev/pts/6` from a separate process and drove a full
bring-up. This is that exchange, verbatim:

```
  > AT                   <- '\r\nOK\r\n'
  > AT+CFUN=1            <- '\r\nOK\r\n'
  > AT+CPIN?             <- '\r\n+CPIN: SIM PIN\r\nOK\r\n'
  > AT+CPIN=1234         <- '\r\nOK\r\n'
  > AT+COPS=0            <- '\r\nOK\r\n'
  > AT+CREG?             <- '\r\n+CREG: 0,1\r\nOK\r\n'
  > AT+CSQ               <- '\r\n+CSQ: 18,99\r\nOK\r\n'
  > AT+CGDCONT=1,"IP","lab.apn" <- '\r\nOK\r\n'
  > AT+CGACT=1,1         <- '\r\nOK\r\n'
  > AT+CGPADDR           <- '\r\n+CGPADDR: 1,"10.64.1.7"\r\nOK\r\n'
```

The `\r\n` are there in the bytes, not just on the terminal: the pty is
configured with `ICRNL`, `OPOST`, `ECHO` and `ECHONL` switched off, because
the default line discipline rewrites exactly the characters this protocol
depends on. Getting a virtual serial port right means turning the terminal
back into a serial line.

`serve --tcp PORT` does the same over a socket, for harnesses that would
rather not deal with device nodes.

## The state machine

```
        AT+CFUN=1            AT+CPIN=correct        AT+COPS=0
OFFLINE ──────────►  (SIM?)  ──────────────► SIM_READY ─────────► REGISTERED
   ▲                 no sim                     ▲                      │
   │                 or pin                     │                      │ AT+CGACT=1,1
   │                 still locked:              │                      ▼
   └──────── AT+CFUN=0 ─────┴─── stays OFFLINE ──┘                    DATA
                                                                        │
                                              AT+CGACT=0,1 ──► REGISTERED
```

Every command is checked against the current state before it does anything
else. Four states, in the order a device actually gets there.

## Commands

| Command | Answers |
|---|---|
| `AT`, `ATE0`, `ATE1`, `AT&F`, `ATO` | `OK` |
| `ATI`, `AT+CGMI`, `AT+CGMM`, `AT+CGMR`, `AT+CGSN`, `AT+CIMI` | identity strings |
| `AT+CFUN`, `AT+CFUN=0`, `AT+CFUN=1` | power state; `0`/`1` move it |
| `AT+CPIN?`, `AT+CPIN=<pin>` | `+CPIN: SIM PIN` / `READY`; unlocking advances the state |
| `AT+COPS?`, `AT+COPS=0` | operator; `=0` registers (needs an unlocked SIM) |
| `AT+CREG?`, `AT+CREG=0/1/2` | registration status and reporting level |
| `AT+CSQ` | `+CSQ: 18,99` |
| `AT+CGDCONT=1,"IP","apn"` | sets the APN |
| `AT+CGACT=1,1`, `AT+CGACT=0,1` | attach / detach |
| `AT+CGPADDR` | `+CGPADDR: 1,"10.64.1.7"` once attached |
| `ATD<number>;`, `ATH` | dial (needs registration) |

Anything else starting with `AT` gets `ERROR`. A bare query and a `?` query
are the same thing — `AT+CSQ` and `AT+CSQ?` both report, because that is what
a real modem does and a harness should not have to know the difference.

## The errors it returns

| Code | Meaning | When |
|---|---|---|
| 3 | operation not allowed | register before unlocking; power commands out of order |
| 10 | SIM not inserted | `AT+CPIN?` with `--no-sim` |
| 11 | SIM PIN required | reported as `+CPIN: SIM PIN`, not as an error |
| 16 | incorrect password | `AT+CPIN=9999` |
| 30 | no network service | `AT+CGACT=1,1` or `ATD` before registration |

```
$ python3 atcmd_fsm.py exec --explain "AT+CGACT=1,1" "AT+CPIN=9999" "AT+FOO=1"
  AT+CGACT=1,1  ->  +CME ERROR 30: no network service
  AT+CPIN=9999  ->  +CME ERROR 16: incorrect password
  AT+FOO=1      ->  ERROR (the modem did not recognise this command)
```

`--explain` is for the reader of a failed CI log, who has the code number
and no idea what it means. The last line is the distinction that matters:
the first two are refusals, the third is a command that does not exist.

## Known limits

- **The command set is a sample, not a spec.** A dozen commands from
  27.007, enough to reproduce bring-up and its common failures. Vendor
  extensions, `AT+CGDCONT` with multiple contexts, and the whole of SMS and
  USSD are absent. It is a test double, not a modem.
- **No timing.** Registration completes on the next command, never after a
  delay. Real bring-up takes seconds and a sequence that is correct but
  impatient works here and fails in the field. Anything testing retry or
  timeout behaviour has to layer the delay on itself.
- **Single session, no multiplexing.** One client, one context. No `+CMUX`,
  no second PDP context, no concurrent voice and data.
- **The pty is not a UART.** It has no baud rate, no framing errors and no
  dropped bytes. Code that works here can still fail on a real UART with a
  marginal clock; the port is convenient, not faithful.
- **`AT+CFUN=?` answers the current value, not the supported range.** The
  test command (`=?)` is treated as a query throughout. A client that parses
  the range out of the response would be misled — noted here rather than
  quietly approximated.
- **No persistence.** Power-cycling resets the APN and everything else, as a
  device would on a cold boot, but there is no `AT&W`/`ATZ` profile.

## Tests

```
python3 -m unittest discover -s tests -v     # 30 tests, no dependencies
```

The suite covers the happy path, each refusal code, argument parsing
(`=x`, `?`, bare), the byte-level rendering, the transport loop (including
two commands arriving in one chunk), and the CLI's exit codes.
