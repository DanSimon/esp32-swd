"""How the probe answers requests CMSIS-DAP says it must handle in a particular
way: DAP_Transfer requests it doesn't implement, and requests cut short. Each
is sent raw through dap.py, and each test checks both the answer and that
nothing reached the target that shouldn't have."""

import time
import warnings

import pytest

from . import dap
from .rigs import Bench

pytestmark = pytest.mark.protocol

# What the B-3 test writes to each board's RAM word first, so a stray write shows.
SENTINEL = 0x5A5A_A5A5
# What a misparsed value-match read would write there instead.
MARKER = 0x02C0_FFEE


def refused(resp: bytes, count: int = 0) -> dap.Transfer:
    """Parse a DAP_Transfer response and check it ended in a protocol error
    after `count` transfers."""
    x = dap.Dap.parse_transfer(resp)
    assert (x.count, x.resp) == (count, dap.PROTOCOL_ERROR), (
        f"{count} done and a protocol error expected, got {x.count} done, "
        f"{dap.resp_name(x.resp)}: {resp.hex()}"
    )
    return x


def value_match_packet(addr: int, marker: int) -> bytes:
    """A three-transfer DAP_Transfer that is harmless as CMSIS-DAP defines it,
    but writes `marker` to `addr` through MEM-AP 0 if its value-match bytes are
    run as requests (the bug this guards against).

    As specified: a value-match read of DPIDR (its match value being an AP TAR
    write request and 3 bytes of `addr`), a match-mask write (its mask being a
    DRW write request and 3 bytes of `marker`), then a DPIDR read (the top
    byte of `marker`). Parsed without the match bytes: a DPIDR read, a TAR
    write of `addr`, a DRW write of `marker`."""
    a = addr.to_bytes(4, "little")
    m = marker.to_bytes(4, "little")
    assert a[3] == dap.XFER_MATCH_MASK, "addr must start with the match-mask request byte"
    assert m[3] == dap.DP_R_DPIDR, "marker must end with a DPIDR read request byte"
    head = [dap.DAP_TRANSFER, 0, 3, dap.DP_R_DPIDR | dap.XFER_VALUE_MATCH]
    return bytes([*head, dap.AP_W_TAR, *a, dap.AP_W_DRW, *m])


def test_unsupported_transfer_bits(probe: Bench) -> None:
    """On each port, DAP_Transfer requests with value match, match mask or
    timestamp set end the command with a protocol error, and none reaches the
    target: a value-match read whose match bytes would write RAM if run leaves
    the RAM word alone, a match-mask write of SELECT leaves AP reads working,
    and a timestamp read returns no data. A plain transfer before a refused
    one runs and is counted."""
    for port in probe.ports:
        what = f"port {port.index}"
        with probe.dap(port.index) as p:
            p.attach()
            p.halt()
            original = p.read_word(port.ram)
            code = p.read_word(port.flash)
            try:
                p.write_word(port.ram, SENTINEL)

                resp = p.command(value_match_packet(port.ram, MARKER))
                got = p.read_word(port.ram)
                assert got == SENTINEL, f"{what}: value-match bytes wrote RAM: {got:#010x}"
                refused(resp)

                # SELECT with APSEL 0xFF: no AP read would reach MEM-AP 0 after it.
                mask = bytes([dap.DP_W_SELECT | dap.XFER_MATCH_MASK]) + (0xFF00_00F0).to_bytes(
                    4, "little"
                )
                refused(p.command(bytes([dap.DAP_TRANSFER, 0, 1]) + mask))
                got = p.read_word(port.flash)
                assert got == code, f"{what}: match mask reached SELECT: read {got:#010x}"

                stamp = bytes([dap.DAP_TRANSFER, 0, 1, dap.DP_R_DPIDR | dap.XFER_TIMESTAMP])
                x = refused(p.command(stamp))
                assert not x.words, f"{what}: timestamp read returned data"

                # A plain read, then a value-match read: the first runs.
                both = bytes(
                    [dap.DAP_TRANSFER, 0, 2, dap.DP_R_DPIDR, dap.DP_R_DPIDR | dap.XFER_VALUE_MATCH]
                ) + port.dpidr.to_bytes(4, "little")
                x = refused(p.command(both), count=1)
                assert x.words == [port.dpidr], f"{what}: first read returned {x.words}"
            finally:
                p.write_abort()
                p.write_word(port.ram, original)
                p.resume()


# Each command cut one byte short, and the answer it must get. DAP_SWJ_Pins is
# checked apart, since its answer is the pins' levels.
SHORT = [
    pytest.param(bytes([dap.DAP_INFO]), bytes([dap.DAP_INFO, 0]), id="info"),
    pytest.param(
        bytes([dap.DAP_HOST_STATUS, 0]), bytes([dap.DAP_HOST_STATUS, dap.DAP_ERROR]), id="host"
    ),
    pytest.param(bytes([dap.DAP_CONNECT]), bytes([dap.DAP_CONNECT, 0]), id="connect"),
    pytest.param(
        bytes([dap.DAP_TRANSFER_CONFIGURE, 0, 0xFF, 0xFF, 0]),
        bytes([dap.DAP_TRANSFER_CONFIGURE, dap.DAP_ERROR]),
        id="transfer_configure",
    ),
    pytest.param(
        bytes([dap.DAP_TRANSFER, 0, 1]),
        bytes([dap.DAP_TRANSFER, 0, dap.PROTOCOL_ERROR]),
        id="transfer_no_request",
    ),
    pytest.param(
        bytes([dap.DAP_TRANSFER, 0, 1, dap.DP_W_SELECT, 0, 0, 0]),
        bytes([dap.DAP_TRANSFER, 0, dap.PROTOCOL_ERROR]),
        id="transfer_short_write",
    ),
    pytest.param(
        bytes([dap.DAP_TRANSFER_BLOCK, 0, 1, 0]),
        bytes([dap.DAP_TRANSFER_BLOCK, 0, 0, dap.PROTOCOL_ERROR]),
        id="block_no_request",
    ),
    pytest.param(
        bytes([dap.DAP_TRANSFER_BLOCK, 0, 2, 0, dap.DP_W_SELECT, 0, 0, 0, 0, 0, 0, 0]),
        bytes([dap.DAP_TRANSFER_BLOCK, 0, 0, dap.PROTOCOL_ERROR]),
        id="block_short_write",
    ),
    pytest.param(
        bytes([dap.DAP_WRITE_ABORT, 0, 0x1E, 0, 0]),
        bytes([dap.DAP_WRITE_ABORT, dap.DAP_ERROR]),
        id="write_abort",
    ),
    pytest.param(bytes([dap.DAP_DELAY, 0]), bytes([dap.DAP_DELAY, dap.DAP_ERROR]), id="delay"),
    pytest.param(
        bytes([dap.DAP_SWJ_CLOCK, 0, 0x12, 0x7A]),
        bytes([dap.DAP_SWJ_CLOCK, dap.DAP_ERROR]),
        id="swj_clock",
    ),
    pytest.param(
        bytes([dap.DAP_SWJ_SEQUENCE, 8]),
        bytes([dap.DAP_SWJ_SEQUENCE, dap.DAP_ERROR]),
        id="swj_sequence",
    ),
    pytest.param(
        bytes([dap.DAP_SWD_CONFIGURE]),
        bytes([dap.DAP_SWD_CONFIGURE, dap.DAP_ERROR]),
        id="swd_configure",
    ),
    pytest.param(
        bytes([dap.DAP_SWD_SEQUENCE, 1, 8]),
        bytes([dap.DAP_SWD_SEQUENCE, dap.DAP_ERROR]),
        id="swd_sequence",
    ),
    pytest.param(bytes([dap.DAP_VENDOR2]), bytes([dap.DAP_VENDOR2, dap.DAP_ERROR]), id="vendor2"),
    pytest.param(
        bytes([dap.DAP_VENDOR5, dap.EVERY_PORT]),
        bytes([dap.DAP_VENDOR5, dap.DAP_ERROR]),
        id="vendor5",
    ),
]


@pytest.mark.parametrize(("request_", "answer"), SHORT)
def test_short_request(probe: Bench, request_: bytes, answer: bytes) -> None:
    """A command cut one byte short gets its command's smallest valid answer
    (DAP_ERROR, or nothing done), and the probe stays in step: a DAP_Vendor3
    straight after gets its own answer. Port 0 only: no wire is involved."""
    with probe.dap(0) as p:
        got = p.command(request_)
        assert got == answer, f"{request_.hex()}: answered {got.hex()}, expected {answer.hex()}"
        assert p.status().status == dap.DAP_OK


def test_short_swd_configure(probe: Bench) -> None:
    """A cut-short DAP_SWD_Configure changes nothing: with a 2-cycle
    turnaround set, which this target doesn't use, DPIDR still reads wrong
    after it, and reads right once the turnaround is set back to 1. Port 0."""
    dpidr = probe.ports[0].dpidr
    with probe.dap(0) as p:
        p.read_dpidr()
        p.swd_configure(1)
        try:
            p.command(bytes([dap.DAP_SWD_CONFIGURE]))
            p.jtag_to_swd()
            x = p.transfer([(dap.DP_R_DPIDR, None)])
            assert not (x.ok and x.words == [dpidr]), "turnaround reset by a cut-short request"
        finally:
            p.swd_configure(0)
        p.jtag_to_swd()
        assert p.dp_read(dap.DP_R_DPIDR) == dpidr


# How long to watch the poll task's view of a target after a session ends:
# several polls, which run every 100 ms.
WATCH_S = 1.0
# The most a DAP_SWJ_Pins with nothing to wait for may take, USB round trip included.
PINS_FAST_S = 0.1


def targets_seen(p: dap.Dap, secs: float) -> list[int]:
    """The target states DAP_Vendor3 reports over `secs`."""
    seen = []
    deadline = time.monotonic() + secs
    while time.monotonic() < deadline:
        seen.append(p.status().target)
        time.sleep(0.02)
    return seen


@pytest.mark.parametrize("end", ["disconnect", "port_reset"])
def test_session_end_resets_settings(probe: Bench, end: str) -> None:
    """On each port, a session that sets a 2-cycle turnaround (which breaks
    DPIDR reads on these targets) and ends, by DAP_Disconnect or a USB port
    reset, leaves the turnaround at its default: the poll task, which uses the
    session's settings, keeps finding the target, and a new session reads
    DPIDR after a line reset with nothing reconfigured."""
    for port in probe.ports:
        what = f"port {port.index}, after {end}"
        with probe.dap(port.index) as p:
            p.read_dpidr()
            p.swd_configure(1)
            p.jtag_to_swd()
            x = p.transfer([(dap.DP_R_DPIDR, None)])
            assert not (x.ok and x.words == [port.dpidr]), f"{what}: turnaround 2 read DPIDR"
            # Leave the target in step, so only the setting can fail the poll task's
            # next read (it skips the line reset for a target it last found).
            p.jtag_to_swd()
            if end == "disconnect":
                p.disconnect()
            else:
                p.port_reset()
            seen = targets_seen(p, WATCH_S)
            assert dap.TARGET_ABSENT not in seen, f"{what}: poll task lost the target"
            assert seen[-1] == dap.TARGET_PRESENT, f"{what}: target state {seen[-1]}"
            p.connect()
            p.jtag_to_swd()
            assert p.dp_read(dap.DP_R_DPIDR) == port.dpidr, what


def test_swj_pins_wait(probe: Bench) -> None:
    """On each port, DAP_SWJ_Pins with a 1 s wait returns at once when nothing
    it drives is selected: no pin selected, SWCLK and SWDIO selected (which it
    doesn't drive), or nRESET selected on a port without one. nRESET reads
    released throughout."""
    for port in probe.ports:
        what = f"port {port.index}"
        with probe.dap(port.index) as p:
            cases = [("nothing", 0, 0), ("SWCLK and SWDIO", 0, dap.PIN_SWCLK | dap.PIN_SWDIO)]
            if p.reset_target() == 0:
                cases.append(("nRESET with no nRESET line", 0, dap.PIN_NRESET))
            for name, out, select in cases:
                start = time.monotonic()
                pins = p.swj_pins(out, select, 1_000_000)
                took = time.monotonic() - start
                assert took < PINS_FAST_S, f"{what}: {name} selected took {took:.3f} s"
                assert pins & dap.PIN_NRESET, f"{what}: {name} selected: nRESET reads low"


# Cortex-M CPUID: read-only, in the System Control Space, which refuses an
# unprivileged access. An unprivileged write to it is a bus error on every chip
# the suite has run on, so it sets the AP's sticky error without changing anything.
CPUID = 0xE000_ED00
# MEM-AP CSW as `dap.CSW_WORD_INC`, but unprivileged (HPROT[1], bit 25, clear).
CSW_UNPRIVILEGED = dap.CSW_WORD_INC & ~(1 << 25)
# DP CTRL/STAT: an AP access faulted.
STICKYERR = 1 << 5
# Words the last-write test writes to each board's RAM.
WRITE_WORDS = 64


def test_last_write_completes(probe: Bench) -> None:
    """On each port, a DAP_TransferBlock write to RAM answers OK, and a
    read-back in the next request matches every word, the last included."""
    for port in probe.ports:
        what = f"port {port.index}"
        with probe.dap(port.index) as p:
            p.attach()
            p.halt()
            original = p.expect_ok(p.read_block(port.ram, WRITE_WORDS), f"{what}: save").words
            pattern = [0xA500_0000 | (port.index << 16) | i for i in range(WRITE_WORDS)]
            try:
                p.expect_ok(p.transfer([(dap.AP_W_TAR, port.ram)]), f"{what}: TAR")
                x = p.transfer_block_write(dap.AP_W_DRW, pattern)
                assert (x.count, x.resp) == (WRITE_WORDS, dap.ACK_OK), f"{what}: {x}"
                got = p.expect_ok(p.read_block(port.ram, WRITE_WORDS), f"{what}: read").words
                assert got == pattern, f"{what}: read back differs"
            finally:
                p.expect_ok(p.transfer([(dap.AP_W_TAR, port.ram)]), f"{what}: TAR")
                p.expect_ok(p.transfer_block_write(dap.AP_W_DRW, original), f"{what}: restore")
                p.resume()


def test_write_fault_reported(probe: Bench) -> None:
    """On each port, an AP write the target faults (an unprivileged write to
    CPUID) reports FAULT on the request that held it, with every transfer
    counted, from DAP_Transfer and DAP_TransferBlock alike; after an ABORT,
    the next request is clean. A board where that write sets no sticky error
    is skipped, by name."""
    skipped = []
    for port in probe.ports:
        what = f"port {port.index}"
        with probe.dap(port.index) as p:
            p.attach()
            p.expect_ok(p.transfer([(dap.AP_W_CSW, CSW_UNPRIVILEGED)]), f"{what}: CSW")
            try:
                x = p.transfer([(dap.AP_W_TAR, CPUID), (dap.AP_W_DRW, 0)])
                if x.ok and not p.dp_read(dap.DP_R_CTRL_STAT) & STICKYERR:
                    skipped.append(f"port {port.index} ({port.chip})")
                    continue
                assert (x.count, x.resp) == (2, dap.ACK_FAULT), (
                    f"{what}: DAP_Transfer: {x.count} done, {dap.resp_name(x.resp)}"
                )
                p.write_abort()

                p.expect_ok(p.transfer([(dap.AP_W_TAR, CPUID)]), f"{what}: TAR")
                # One word: a second would find the sticky error already set.
                x = p.transfer_block_write(dap.AP_W_DRW, [0])
                assert (x.count, x.resp) == (1, dap.ACK_FAULT), (
                    f"{what}: DAP_TransferBlock: {x.count} done, {dap.resp_name(x.resp)}"
                )
            finally:
                p.write_abort()
                p.expect_ok(p.transfer([(dap.AP_W_CSW, dap.CSW_WORD_INC)]), f"{what}: CSW")
            p.read_word(port.flash)
            cs = p.dp_read(dap.DP_R_CTRL_STAT)
            assert not cs & STICKYERR, f"{what}: sticky error after ABORT: {cs:#010x}"
    if len(skipped) == len(probe.ports):
        pytest.skip(f"no board faults the write: {', '.join(skipped)}")
    if skipped:
        warnings.warn(f"skipped, no fault: {', '.join(skipped)}", stacklevel=1)


@pytest.mark.usb
@pytest.mark.parametrize("words", [127, 31])
def test_full_frame_response(probe: Bench, words: int) -> None:
    """Port 0: a block read whose response fills whole frames, read into
    exactly the packet size `DAP_Info` reports, then a DPIDR read: the second
    answer is the DPIDR read's, and nothing is left on the endpoint. 127 words
    fill the packet (512 bytes), so the probe sends no ZLP; 31 words fill two
    frames (128 bytes), so it ends them with one."""
    port = probe.ports[0]
    with probe.dap(0) as p:
        p.attach()
        x = p.read_block(port.flash, words)
        assert (x.count, x.resp) == (words, dap.ACK_OK), f"block read: {x.count}, {x.resp}"
        assert 4 + 4 * words == (dap.PACKET_SIZE if words == 127 else 2 * dap.FRAME)
        assert p.dp_read(dap.DP_R_DPIDR) == port.dpidr
        assert p.drain() == 0, "responses left on the endpoint"
