"""Tests for atcmd_fsm. No real modem, no shell, no port left open."""

from __future__ import annotations

import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import atcmd_fsm
from atcmd_fsm import Modem, Response, State, cme, error

MAX_CMD = atcmd_fsm.MAX_CMD


class BringUpTests(unittest.TestCase):
    def test_power_on_with_a_locked_sim_stops_at_offline(self) -> None:
        modem = Modem()
        modem.execute("AT+CFUN=1")
        self.assertTrue(modem.powered)
        self.assertEqual(modem.state, State.OFFLINE)

    def test_full_bring_up_reaches_data(self) -> None:
        modem = Modem()
        steps = [
            "AT+CFUN=1",
            "AT+CPIN=1234",
            "AT+COPS=0",
            "AT+CGDCONT=1,\"IP\",\"lab.apn\"",
            "AT+CGACT=1,1",
        ]
        for step in steps:
            response = modem.execute(step)
            self.assertTrue(response.ok, f"{step} -> {response.final}")
        self.assertEqual(modem.state, State.DATA)
        self.assertEqual(modem.apn, "lab.apn")

    def test_power_off_returns_to_offline(self) -> None:
        modem = Modem(locked=False)
        modem.execute("AT+CFUN=1")
        modem.execute("AT+COPS=0")
        modem.execute("AT+CGACT=1,1")
        self.assertEqual(modem.state, State.DATA)
        modem.execute("AT+CFUN=0")
        self.assertEqual(modem.state, State.OFFLINE)
        self.assertFalse(modem.powered)

    def test_power_off_drops_the_data_context(self) -> None:
        modem = Modem(locked=False)
        for step in ("AT+CFUN=1", "AT+COPS=0", "AT+CGACT=1,1"):
            modem.execute(step)
        modem.execute("AT+CFUN=0")
        modem.execute("AT+CFUN=1")
        self.assertEqual(modem.state, State.SIM_READY)
        self.assertFalse(modem.execute("AT+CGACT=1,1").ok)


class ErrorCodeTests(unittest.TestCase):
    """Every refusal must carry the cause, not just 'something went wrong'."""

    def test_no_sim_reports_10(self) -> None:
        modem = Modem(sim_present=False)
        response = modem.execute("AT+CPIN?")
        self.assertEqual(response.cme_code, 10)

    def test_wrong_pin_reports_16(self) -> None:
        modem = Modem()
        modem.execute("AT+CFUN=1")
        response = modem.execute("AT+CPIN=9999")
        self.assertEqual(response.cme_code, 16)

    def test_unlocked_sim_can_be_pinned_before_power_on(self) -> None:
        modem = Modem()
        response = modem.execute("AT+CPIN?")
        self.assertEqual(response.lines, ["+CPIN: SIM PIN"])

    def test_context_before_registration_reports_30(self) -> None:
        modem = Modem(locked=False)
        modem.execute("AT+CFUN=1")
        response = modem.execute("AT+CGACT=1,1")
        self.assertEqual(response.cme_code, 30)
        self.assertFalse(response.ok)

    def test_dial_before_registration_reports_30(self) -> None:
        modem = Modem(locked=False)
        modem.execute("AT+CFUN=1")
        self.assertEqual(modem.execute("ATD123456;").cme_code, 30)

    def test_register_before_unlock_reports_3(self) -> None:
        modem = Modem()
        modem.execute("AT+CFUN=1")
        self.assertEqual(modem.execute("AT+COPS=0").cme_code, 3)

    def test_unknown_command_is_error_not_a_cme(self) -> None:
        modem = Modem()
        response = modem.execute("AT+FOO=1")
        self.assertEqual(response.final, "ERROR")
        self.assertIsNone(response.cme_code)

    def test_every_cme_code_has_a_meaning(self) -> None:
        for code in (atcmd_fsm.CME_OPERATION_NOT_ALLOWED,
                     atcmd_fsm.CME_SIM_NOT_INSERTED,
                     atcmd_fsm.CME_SIM_PIN_REQUIRED,
                     atcmd_fsm.CME_INCORRECT_PASSWORD,
                     atcmd_fsm.CME_NO_NETWORK_SERVICE):
            self.assertIn(code, atcmd_fsm.CME_MEANING)


class QueryTests(unittest.TestCase):
    def test_bare_and_question_form_agree(self) -> None:
        for command in ("AT+CSQ", "AT+CSQ?", "at+csq", "At+Csq?"):
            modem = Modem(locked=False)
            modem.execute("AT+CFUN=1")
            self.assertEqual(modem.execute(command).lines, ["+CSQ: 18,99"])

    def test_cgpaddr_requires_an_active_context(self) -> None:
        modem = Modem(locked=False)
        modem.execute("AT+CFUN=1")
        self.assertEqual(modem.execute("AT+CGPADDR").cme_code, 30)
        modem.execute("AT+COPS=0")
        modem.execute("AT+CGACT=1,1")
        self.assertEqual(modem.execute("AT+CGPADDR").lines, ['+CGPADDR: 1,"10.64.1.7"'])

    def test_cfun_reports_current_state(self) -> None:
        modem = Modem()
        self.assertEqual(modem.execute("AT+CFUN?").lines, ["+CFUN: 0"])
        modem.execute("AT+CFUN=1")
        self.assertEqual(modem.execute("AT+CFUN?").lines, ["+CFUN: 1"])

    def test_creg_reports_searching_before_registration(self) -> None:
        modem = Modem(locked=False)
        modem.execute("AT+CFUN=1")
        self.assertEqual(modem.execute("AT+CREG?").lines, ["+CREG: 0,2"])
        modem.execute("AT+COPS=0")
        self.assertEqual(modem.execute("AT+CREG?").lines, ["+CREG: 0,1"])

    def test_creg_reporting_level_is_remembered(self) -> None:
        modem = Modem(locked=False)
        modem.execute("AT+CREG=2")
        self.assertEqual(modem.execute("AT+CREG?").lines, ["+CREG: 2,2"])

    def test_identity_commands(self) -> None:
        modem = Modem()
        self.assertEqual(modem.execute("AT+CGMI").lines, ["LabModem"])
        self.assertEqual(modem.execute("AT+CGSN").lines, ["356938035643809"])

    def test_empty_line_is_ok(self) -> None:
        self.assertTrue(Modem().execute("").ok)
        self.assertTrue(Modem().execute("\r\n").ok)

    def test_overlong_command_is_refused(self) -> None:
        modem = Modem()
        response = modem.execute("AT" + "X" * MAX_CMD)
        self.assertEqual(response.final, "ERROR")


class RenderTests(unittest.TestCase):
    def test_bare_ok(self) -> None:
        self.assertEqual(Response().render(), "\r\nOK\r\n")

    def test_information_line_precedes_final(self) -> None:
        self.assertEqual(Response(["+CSQ: 18,99"]).render(), "\r\n+CSQ: 18,99\r\nOK\r\n")

    def test_cme_rendering_and_code(self) -> None:
        response = cme(30)
        self.assertEqual(response.render(), "\r\n+CME ERROR: 30\r\n")
        self.assertEqual(response.cme_code, 30)
        self.assertFalse(response.ok)

    def test_error_is_not_a_cme(self) -> None:
        self.assertEqual(error().final, "ERROR")
        self.assertIsNone(error().cme_code)


class TransportTests(unittest.TestCase):
    def test_serve_loop_answers_each_line(self) -> None:
        modem = Modem(locked=False)
        chunks = [b"AT\r\n", b"AT+CFUN=1\r\n", b""]
        written: list[bytes] = []

        def read():
            return chunks.pop(0) if chunks else b""

        def write(data: bytes) -> None:
            written.append(data)

        rc = atcmd_fsm._serve_loop(modem, read, write, quiet=True)
        self.assertEqual(rc, 0)
        self.assertEqual(written, [b"\r\nOK\r\n", b"\r\nOK\r\n"])

    def test_serve_loop_handles_two_commands_in_one_chunk(self) -> None:
        modem = Modem(locked=False)
        chunks = [b"AT\r\nAT+CFUN=1\r\n", b""]
        written: list[bytes] = []

        def read():
            return chunks.pop(0) if chunks else b""

        rc = atcmd_fsm._serve_loop(modem, read, lambda d: written.append(d), quiet=True)
        self.assertEqual(rc, 0)
        self.assertEqual(len(written), 2)


class CliTests(unittest.TestCase):
    def run_cli(self, argv: list[str]) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out):
            rc = atcmd_fsm.main(argv)
        return rc, out.getvalue()

    def test_exit_0_when_every_command_is_ok(self) -> None:
        rc, out = self.run_cli(["exec", "AT", "AT+CFUN=1"])
        self.assertEqual(rc, 0)
        self.assertIn("0 command(s) refused", out)

    def test_exit_1_when_a_command_is_refused(self) -> None:
        rc, out = self.run_cli(["exec", "AT+CGACT=1,1"])
        self.assertEqual(rc, 1)
        self.assertIn("+CME ERROR: 30", out)
        self.assertIn("1 command(s) refused", out)

    def test_explain_names_the_cause(self) -> None:
        rc, out = self.run_cli(["--no-sim", "exec", "--explain", "AT+CPIN?"])
        self.assertEqual(rc, 1)
        self.assertIn("SIM not inserted", out)

    def test_explain_separates_unrecognised_from_refused(self) -> None:
        _, out = self.run_cli(["exec", "--explain", "AT+FOO"])
        self.assertIn("did not recognise", out)


if __name__ == "__main__":
    unittest.main()
