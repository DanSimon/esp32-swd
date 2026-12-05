//! SWD driver implemented over the ESP32-S3 SPI peripheral, plus the shared
//! SWD protocol types (`Ack`, `Request`) used across the DAP layer. It connects SPI2
//! and nRESET to a port row's pads (`config::PORTS`) and, with `multiport`, moves them
//! between rows.

// Wire protocol reference: ARM IHI0031 (ADIv5), Section B4 "Serial Wire Debug".
//
// Hardware wiring, per port row (`swdio` and `swdio_sense` may be one pad):
//   SPI MOSI (swdio, open-drain) ──100Ω──┬── SWDIO (target)
//   SPI MISO (swdio_sense) ──────────────┘
//   SPI SCK  (swclk) ──────────────────────── SWDCLK (target)
//
// When MOSI=1 (line released), the target may pull SWDIO low; MISO captures
// the result.  When MOSI=0, it pulls low through the resistor.
//
// Protocol framing: every transfer is issued as TWO SPI bursts, because the
// data phase is conditional on the ACK the target returns.
//
//   Phase A (8 + (turnaround-1) + 3 bits): request, turnaround, ACK.
//     tx = [request byte, then all 1s (line released so the target can drive)]
//     ack = rx bits [8+turnaround-1 .. 8+turnaround+1]
//
//   Phase B, only if ACK == OK:
//     read : Data(32) + Parity(1) + turnaround       — line released throughout
//     write: (turnaround+1) + Data(32) + Parity(1)   — host drives the data
//
// The ±1 on those two turnarounds is the one thing to understand here, and it is
// NOT the target deviating from the spec — the target uses nominal framing.  Our
// MISO capture lags one cycle: a burst's last sample is taken from the line
// AFTER its final edge, so every captured bit sits one index below the cycle
// that produced it.  Two consequences, pulling in opposite directions:
//
//   * Phase A must stop one edge SHORT (turnaround-1) or the read data phase,
//     which resumes wherever phase A stopped, loses its first bit.
//   * A write must then put its data one edge LATE (turnaround+1), because
//     transmit has no lag — the target still wants the data at the nominal
//     offset, and phase A didn't clock the edge that would have got it there.
//
// Both offsets were measured against a live DP rather than derived — by sweeping
// the ACK position for phase A, and by sweeping the pre-data gap for phase B.
//
// It is a protocol error to clock the data phase after a WAIT or FAULT ACK
// unless the host has explicitly asked for it via DAP_SWD_Configure's data-phase
// bit (ARM IHI0031, B4.2 "Sticky flags and DP error responses").  The target
// terminates the transaction at the ACK and starts hunting for the next packet's
// start bit, so the 33 released (high) cycles of a read data phase look like a
// start bit followed by a malformed request: the target latches a protocol
// error and stops answering until the next line reset.  Since a WAIT is the
// normal response to a busy AP (flash/RRAM programming) and a FAULT follows any
// sticky error, clocking the data phase unconditionally desynchronizes the wire
// during exactly the operations that matter.
//
// Trailing idle cycles are driven LOW for the same reason: a released (high)
// line with the clock running is indistinguishable from a start bit.

use esp_hal::Blocking;
#[cfg(all(probe, feature = "multiport"))]
use esp_hal::gpio::OutputSignal;
use esp_hal::gpio::{AnyPin, DriveMode, Flex, InputConfig, OutputConfig};
use esp_hal::peripherals::SPI2;
use esp_hal::spi::master::{Config, Spi};
use esp_hal::spi::{BitOrder, Mode};
use esp_hal::time::Rate;

/// 3-bit ACK field returned by the target.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Ack {
    Ok = 0b001,
    Wait = 0b010,
    Fault = 0b100,
}

/// A single SWD request, decoded from the CMSIS-DAP transfer byte.
#[derive(Copy, Clone)]
pub struct Request {
    pub apndp: bool, // true = AP, false = DP
    pub rnw: bool,   // true = read, false = write
    pub addr: u8,    // A[3:2] as a 2-bit value (0..=3; bit0=A[2], bit1=A[3])
}

impl Request {
    /// Encode to the 8-bit wire request byte.
    /// Format: START(1), APnDP, RnW, `A[2]`, `A[3]`, parity, STOP(0), PARK(1)
    pub fn encode(&self) -> u8 {
        let apndp = self.apndp as u8;
        let rnw = self.rnw as u8;
        let a2 = self.addr & 1;
        let a3 = (self.addr >> 1) & 1;
        let parity = (apndp ^ rnw ^ a2 ^ a3) & 1;
        0x81 | (apndp << 1) | (rnw << 2) | (a2 << 3) | (a3 << 4) | (parity << 5)
    }
}

/// SPI configuration for the SWD wire format (Mode 0, LSB-first) at `freq_hz`.
///
/// Mode 0 (CPHA=0) presents each bit BEFORE its clock edge, so the first and
/// last bit of a burst are delivered like any other.  Mode 1 launches MOSI on
/// the leading edge instead: at a burst's first edge the line still holds the
/// previous burst's value, and its last bit is launched with no further edge
/// to carry it.  Interior bits survive that, and transfers resynchronize on
/// their start bit, so mode 1 mostly works; but any sequence that spans a
/// burst boundary (the 16-bit JTAG-to-SWD word, say) loses the bits at its
/// edges.
fn spi_config(freq_hz: u32) -> Config {
    Config::default()
        .with_frequency(Rate::from_hz(freq_hz))
        .with_mode(Mode::_0)
        .with_read_bit_order(BitOrder::LsbFirst)
        .with_write_bit_order(BitOrder::LsbFirst)
}

/// SPI2's clock source, the APB clock. SCK is this divided by `pre × n` (`pre` 1–16, `n`
/// 2–64), or this clock itself.
const SPI_SOURCE_HZ: u32 = 80_000_000;
/// The largest divider SPI2 can make, `16 × 64`.
const MAX_DIVIDER: u32 = 1024;
/// SPI2's slowest clock, 78.125 kHz.
pub const MIN_CLOCK_HZ: u32 = SPI_SOURCE_HZ / MAX_DIVIDER;
/// SPI2's fastest clock, its source undivided.
pub const MAX_CLOCK_HZ: u32 = SPI_SOURCE_HZ;

/// Whether SPI2 can divide its source by `d`: 1 (the source itself), or `pre × n`.
const fn divider_exists(d: u32) -> bool {
    if d == 1 {
        return true;
    }
    let mut n = 2;
    while n <= 64 {
        if d.is_multiple_of(n) && d / n <= 16 {
            return true;
        }
        n += 1;
    }
    false
}

/// The SWD clock a request for `hz` gets: the fastest SPI2 can make at or below
/// `min(hz, MAX_CLOCK_HZ)`, or `MIN_CLOCK_HZ` for a request below that. A host
/// slowing the clock for a marginal target expects at most what it asked for, and
/// esp-hal's divider search picks the nearest speed, which can be faster; handed a
/// speed this returns, it lands on it exactly.
pub const fn clock_for(hz: u32) -> u32 {
    let hz = if hz < MAX_CLOCK_HZ { hz } else { MAX_CLOCK_HZ };
    if hz <= MIN_CLOCK_HZ {
        return MIN_CLOCK_HZ;
    }
    // The smallest `d` with `SPI_SOURCE_HZ / d <= hz` in integer division, which is how a
    // speed like 80 MHz / 6 is written (13_333_333): rounding the quotient up instead
    // would take that request one divider slower.
    let mut d = SPI_SOURCE_HZ / (hz + 1) + 1;
    while !divider_exists(d) {
        d += 1;
    }
    SPI_SOURCE_HZ / d
}

// Every speed SPI2 makes gets itself.
const _: () = {
    let mut d = 1;
    while d <= MAX_DIVIDER {
        let hz = SPI_SOURCE_HZ / d;
        if divider_exists(d) {
            assert!(
                clock_for(hz) == hz,
                "clock_for must map each SPI2 speed to itself"
            );
        }
        d += 1;
    }
};

const _: () = assert!(
    clock_for(crate::config::SWD_DEFAULT_FREQ_HZ) == crate::config::SWD_DEFAULT_FREQ_HZ,
    "SWD_DEFAULT_FREQ_HZ must be a speed SPI2 can make exactly"
);

/// Number of idle (SWDIO low) cycles clocked after every transfer.
const TRAILING_IDLE_CYCLES: usize = 2;

/// SWD driver backed by SPI2 (full-duplex, Mode 0, LSB-first).
pub struct SwdDriver {
    // Held to own SPI2 for the lifetime of the driver.  Most of
    // the driver bypasses it and programs the peripheral directly (see
    // `xfer_bits`); only the byte-aligned `xfer` actually goes through it.
    spi: Spi<'static, Blocking>,
    /// Open-drain nRESET, if the port on the wire has one, with its input on so its
    /// level can be read (`nreset_pad`); without it the target can only be reset over
    /// SWD. A `test-swd` build never resets.
    #[cfg(probe)]
    nreset: Option<Flex<'static>>,
    /// Turnaround period in clock cycles (1..=4), from DAP_SWD_Configure.
    turnaround: usize,
    /// When set, still clock a dummy data phase after a WAIT/FAULT ACK.
    /// Off by default; only a host that sets DAP_SWD_Configure bit 2 wants it.
    data_phase: bool,
    /// The SCK speed SPI2 is programmed for, in Hz.
    #[cfg(probe)]
    clock_hz: u32,
}

/// Builds a bit sequence LSB-first into an `N`-byte buffer for `xfer_bits`.
struct BitWriter<const N: usize> {
    buf: [u8; N],
    len: usize,
}

impl<const N: usize> BitWriter<N> {
    const fn new() -> Self {
        Self {
            buf: [0; N],
            len: 0,
        }
    }

    /// Append the low `count` bits of `val`, LSB first.
    fn push(&mut self, val: u32, count: usize) {
        for i in 0..count {
            if (val >> i) & 1 != 0 {
                self.buf[self.len >> 3] |= 1 << (self.len & 7);
            }
            self.len += 1;
        }
    }

    /// Append `count` copies of `bit`.
    fn push_run(&mut self, bit: bool, count: usize) {
        for _ in 0..count {
            if bit {
                self.buf[self.len >> 3] |= 1 << (self.len & 7);
            }
            self.len += 1;
        }
    }

    /// Byte length needed to hold `len` bits.
    fn byte_len(&self) -> usize {
        self.len.div_ceil(8)
    }
}

/// Extract `count` bits starting at bit `start` (LSB-first within each byte).
fn get_bits(buf: &[u8], start: usize, count: usize) -> u32 {
    let mut v = 0u32;
    for i in 0..count {
        let b = start + i;
        if buf[b >> 3] & (1 << (b & 7)) != 0 {
            v |= 1 << i;
        }
    }
    v
}

impl SwdDriver {
    /// Build the driver over SPI2, on no pads and with no nRESET: `Ports::new` (or the
    /// `test-swd` bring-up) connects it to a port row with `connect_port`, which makes
    /// SWDIO open-drain before SPI2 drives it. The clock starts at `SWD_DEFAULT_FREQ_HZ`.
    pub fn new(spi2: SPI2<'static>) -> Self {
        let clock_hz = crate::config::SWD_DEFAULT_FREQ_HZ;
        let spi = Spi::new(spi2, spi_config(clock_hz)).unwrap();
        Self {
            spi,
            #[cfg(probe)]
            nreset: None,
            turnaround: 1,
            data_phase: false,
            #[cfg(probe)]
            clock_hz,
        }
    }

    #[cfg(probe)]
    /// Run the clock at `hz`, a speed `clock_for` returned. Reprograms SPI2 only when
    /// the speed changes, so applying a session's clock before every command is free
    /// while it stays the same.
    ///
    /// `apply_config` rewrites only the clock register, the bit order and the mode bits;
    /// `xfer_bits` sets the framing bits it needs before every burst, so the two don't
    /// disturb each other.
    pub fn set_clock(&mut self, hz: u32) {
        if hz != self.clock_hz {
            // Only fails for a speed outside SPI2's range, which `clock_for` never gives.
            let _ = self.spi.apply_config(&spi_config(hz));
            self.clock_hz = hz;
        }
    }

    #[cfg(probe)]
    /// Apply DAP_SWD_Configure: `bits[1:0]` = turnaround period - 1, `bit[2]` = always
    /// generate a data phase (even on WAIT/FAULT).
    pub fn configure(&mut self, cfg: u8) {
        self.turnaround = (cfg & 0x03) as usize + 1;
        self.data_phase = (cfg & 0x04) != 0;
    }

    // Send buf as MOSI and overwrite it with MISO.  Byte-granular; only
    // `jtag_to_swd` (a whole number of bytes) can use it.
    #[inline]
    fn xfer(&mut self, buf: &mut [u8]) {
        let _ = self.spi.transfer(buf);
    }

    // Full-duplex SPI transfer of EXACTLY `bit_count` bits (not rounded up to a
    // whole byte). TX is taken from `buf`; RX overwrites `buf`. Up to 512 bits.
    //
    // esp-hal's `transfer` is byte-granular, so a partial-byte SWD/SWJ sequence
    // would clock up to 7 extra SWDCLK edges (corrupting probe-rs's connect /
    // line-reset / JTAG-to-SWD switch).  Here we drive the SPI2 peripheral
    // directly via its CPU buffer (W0..W15) and the MS_DLEN bit-length register,
    // which clocks the exact edge count.  This coexists with the esp-hal `Spi`
    // driver: every subsequent `spi.transfer()` re-programs MS_DLEN and the W
    // buffer, so nothing here persists harmfully.
    fn xfer_bits(&mut self, buf: &mut [u8], bit_count: usize) {
        if bit_count == 0 {
            return;
        }
        debug_assert!(bit_count <= 512);
        let nwords = bit_count.div_ceil(32);

        // ESP32-S3 GP-SPI2 register block.
        const SPI2_BASE: u32 = 0x6002_4000;
        const CMD: u32 = SPI2_BASE; // 0x00: UPDATE=bit23, USR=bit24
        const USER: u32 = SPI2_BASE + 0x10; // 0x10
        const MS_DLEN: u32 = SPI2_BASE + 0x1C; // 0x1C: bits[17:0] = bit_num-1
        const W0: u32 = SPI2_BASE + 0x98; // 0x98: CPU buffer W0..W15

        unsafe {
            let cmd = CMD as *mut u32;
            let w = W0 as *mut u32;

            // Force full-duplex, data-only framing (no command/addr/dummy phase).
            // doutdin=0, usr_mosi=27, usr_miso=28; clear sio=17/dummy=29/addr=30/cmd=31.
            let mut u = core::ptr::read_volatile(USER as *const u32);
            u |= (1 << 0) | (1 << 27) | (1 << 28);
            u &= !((1 << 17) | (1 << 29) | (1 << 30) | (1 << 31));
            core::ptr::write_volatile(USER as *mut u32, u);

            // Load TX into the CPU buffer (little-endian words), zero-padded.
            for i in 0..nwords {
                let mut word = 0u32;
                for b in 0..4 {
                    let idx = i * 4 + b;
                    if idx < buf.len() {
                        word |= (buf[idx] as u32) << (b * 8);
                    }
                }
                core::ptr::write_volatile(w.add(i), word);
            }

            // Exact bit length (register holds bit_num - 1).
            core::ptr::write_volatile(MS_DLEN as *mut u32, (bit_count as u32 - 1) & 0x0003_FFFF);

            // Latch config from APB into the SPI clock domain (SPI_UPDATE = bit 23).
            core::ptr::write_volatile(cmd, core::ptr::read_volatile(cmd) | (1 << 23));
            while core::ptr::read_volatile(cmd) & (1 << 23) != 0 {}

            // Trigger the transfer (SPI_USR = bit 24); wait for completion.
            core::ptr::write_volatile(cmd, core::ptr::read_volatile(cmd) | (1 << 24));
            while core::ptr::read_volatile(cmd) & (1 << 24) != 0 {}

            // Read MISO back into buf.
            for (i, chunk) in buf.chunks_mut(4).enumerate().take(nwords) {
                let bytes = core::ptr::read_volatile(w.add(i)).to_le_bytes();
                chunk.copy_from_slice(&bytes[..chunk.len()]);
            }
        }
    }

    /// JTAG-to-SWD switching sequence (ARM IHI0031 §B4.3.3):
    ///   line reset → 0xE79E (16 bits, LSB first) → line reset → 8 idle clocks
    ///
    /// Only the poll task and the `test-swd` bring-up path need this; a host drives
    /// the switch itself through `DAP_SWJ_Sequence`.
    pub fn jtag_to_swd(&mut self) {
        // 7 bytes line-reset, magic word [0x9E, 0xE7], 7 bytes line-reset, 1 byte idle
        let mut buf: [u8; 17] = [
            0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, // line reset (56 bits)
            0x9E, 0xE7, // 0xE79E LSB-first
            0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, // line reset (56 bits)
            0x00, // 8 idle clocks
        ];
        self.xfer(&mut buf);
    }

    #[cfg(probe)]
    /// Wake a dormant SWD multidrop DP and select the one whose TARGETID is
    /// `targetsel` (ARM IHI0031 §B4.3.4-5), leaving the wire ready for a DPIDR read:
    ///   line reset → JTAG-to-dormant → selection alert → SWD activation →
    ///   line reset and idle → TARGETSEL write
    ///
    /// These are the bits probe-rs sends. TARGETSEL goes out as a raw sequence with
    /// its ACK phase released: no DP drives that ACK, by design, so a transfer would
    /// stop at it. Only the poll task needs this; a host selects through
    /// `DAP_SWJ_Sequence`.
    pub fn select_multidrop(&mut self, targetsel: u32) {
        let mut w = BitWriter::<48>::new();
        w.push_run(true, 51);
        w.push(0x33BB_BBBA, 31);
        // The alert: 8 high to leave any half-seen alert, then 128 bits, low word first.
        w.push_run(true, 8);
        for word in [0x6209_F392, 0x8685_2D95, 0xE3DD_AFE9, 0x19BC_0EA2] {
            w.push(word, 32);
        }
        // 4 low cycles, then the SWD activation code.
        w.push(0x1A0, 12);
        w.push_run(true, 51);
        w.push_run(false, 3);
        // TARGETSEL request header (0x99), 5 released cycles for turnaround, ACK and
        // turnaround, the data and its parity, then 2 idle.
        w.push(0x99, 8);
        w.push_run(true, 5);
        w.push(targetsel, 32);
        w.push(targetsel.count_ones() & 1, 1);
        w.push_run(false, 2);
        let (len, nbytes) = (w.len, w.byte_len());
        let mut buf = w.buf;
        self.xfer_bits(&mut buf[..nbytes], len);
    }

    #[cfg(probe)]
    /// Drive an arbitrary bit sequence on SWDIO (used by DAP_SWJ_Sequence).
    /// Data is LSB-first within each byte. Clocks EXACTLY `bit_count` edges — no
    /// byte-rounding — so non-byte-aligned switch/reset sequences are bit-exact.
    pub fn drive_sequence(&mut self, data: &[u8], bit_count: usize) {
        if bit_count == 0 {
            return;
        }
        let byte_count = bit_count.div_ceil(8);
        let mut buf = [0u8; 64];
        let buf = &mut buf[..byte_count.min(64)];
        let copy_len = byte_count.min(data.len()).min(buf.len());
        buf[..copy_len].copy_from_slice(&data[..copy_len]);
        self.xfer_bits(buf, bit_count);
    }

    #[cfg(probe)]
    /// Capture `bit_count` bits from SWDIO into `out` (LSB-first per byte).
    /// Caller must zero `out` before calling. Clocks EXACTLY `bit_count` edges;
    /// bits past `bit_count` in the final byte are left untouched (caller masks).
    pub fn capture_sequence(&mut self, bit_count: usize, out: &mut [u8]) {
        if bit_count == 0 {
            return;
        }
        let byte_count = bit_count.div_ceil(8);
        let out_len = out.len();
        let buf = &mut out[..byte_count.min(out_len)];
        // Drive MOSI=1 (high-Z) so target can drive the line.
        for b in buf.iter_mut() {
            *b = 0xFF;
        }
        self.xfer_bits(buf, bit_count);
    }

    /// Clock the request/turnaround/ACK phase and decode the 3-bit ACK.
    /// The line is released (MOSI high) from the turnaround onwards.
    ///
    /// The ACK lands one cycle earlier than the nominal framing predicts —
    /// measured at index 8 with the default 1-cycle turnaround, i.e. directly
    /// after the 8 request bits.  This is our capture path lagging by a cycle,
    /// NOT the target skipping its turnaround: the final sample of a burst comes
    /// from the line after the last edge, so every captured bit sits one index
    /// below the cycle that produced it.
    ///
    /// So this phase must stop one edge short, which is what keeps the read data
    /// phase aligned at index 0 of the next burst.  Being one cycle long instead
    /// costs the read its first data bit.  The flip side is that `write()` has to
    /// ADD that cycle back, since transmit has no such lag — see there.
    fn xfer_request(&mut self, req: Request) -> u8 {
        let ack_gap = self.turnaround - 1;
        let mut w = BitWriter::<8>::new();
        w.push(req.encode() as u32, 8);
        w.push_run(true, ack_gap + 3);

        let (len, nbytes) = (w.len, w.byte_len());
        let mut buf = w.buf;
        self.xfer_bits(&mut buf[..nbytes], len);

        get_bits(&buf, 8 + ack_gap, 3) as u8
    }

    /// Clock `released` cycles with SWDIO high-Z, then `low` idle cycles driven low.
    /// Closes out a transfer that has no data phase.
    fn xfer_tail(&mut self, released: usize, low: usize) {
        let mut w = BitWriter::<8>::new();
        w.push_run(true, released);
        w.push_run(false, low);
        if w.len == 0 {
            return;
        }
        let (len, nbytes) = (w.len, w.byte_len());
        let mut buf = w.buf;
        self.xfer_bits(&mut buf[..nbytes], len);
    }

    /// Close out a transfer whose ACK was not OK, honoring the configured data
    /// phase. `rnw` selects who would have owned the (skipped) data phase.
    fn abandon(&mut self, rnw: bool) {
        let dummy = if self.data_phase { 33 } else { 0 };
        if rnw {
            // Target would have driven the data; the turnaround follows it.
            self.xfer_tail(dummy + self.turnaround, TRAILING_IDLE_CYCLES);
        } else {
            // Turnaround back to the host first, then the host's dummy data
            // phase — driven LOW, so it can never look like a start bit.
            self.xfer_tail(self.turnaround, dummy + TRAILING_IDLE_CYCLES);
        }
    }

    /// SWD read transfer. Returns (Ack, data), or Err(raw_ack) on error
    /// (0xFF = data parity mismatch).
    pub fn read(&mut self, req: Request) -> Result<(Ack, u32), u8> {
        let ack_val = self.xfer_request(req);
        let ack = match ack_val {
            0b001 => Ack::Ok,
            0b010 => Ack::Wait,
            0b100 => Ack::Fault,
            _ => {
                // No valid ACK: the target may be mid-transaction or wedged.
                // Back off a full data phase plus turnaround so the line is
                // parked cleanly before the caller retries or resets.
                self.xfer_tail(33 + self.turnaround, TRAILING_IDLE_CYCLES);
                return Err(ack_val);
            }
        };

        if ack != Ack::Ok {
            self.abandon(true);
            return Ok((ack, 0));
        }

        // Data(32) + Parity(1) + turnaround, all with the line released.
        let mut w = BitWriter::<8>::new();
        w.push_run(true, 33 + self.turnaround);
        w.push_run(false, TRAILING_IDLE_CYCLES);
        let (len, nbytes) = (w.len, w.byte_len());
        let mut buf = w.buf;
        self.xfer_bits(&mut buf[..nbytes], len);

        let data = get_bits(&buf, 0, 32);
        let parity = get_bits(&buf, 32, 1);

        if (data.count_ones() & 1) != parity {
            return Err(0xFF);
        }

        Ok((Ack::Ok, data))
    }

    /// SWD write transfer. Returns the ACK, or Err(raw_ack) on a bad ACK pattern.
    pub fn write(&mut self, req: Request, data: u32) -> Result<Ack, u8> {
        let ack_val = self.xfer_request(req);
        let ack = match ack_val {
            0b001 => Ack::Ok,
            0b010 => Ack::Wait,
            0b100 => Ack::Fault,
            _ => {
                self.xfer_tail(33 + self.turnaround, TRAILING_IDLE_CYCLES);
                return Err(ack_val);
            }
        };

        if ack != Ack::Ok {
            self.abandon(false);
            return Ok(ack);
        }

        // Turnaround back to the host, then Data(32) + Parity(1).
        //
        // LENGTHENED by one cycle, the opposite of `xfer_request`.  Transmit has
        // no capture lag, so the target wants its data at the nominal offset —
        // but phase A stopped one edge short to keep the capture aligned, so
        // that missing edge has to be made up here.  Hence `turnaround + 1`.
        //
        // Measured directly by sweeping the gap and writing a distinct pattern
        // per candidate: gap 2 reads back exactly, gap 1 reads back `data >> 1`.
        //
        // A short gap is self-sustaining, so its symptom doesn't point at its
        // cause.  The target latches `data >> n`; for the `0x50000000` CTRL/STAT
        // power-up write the shifted value misses both *PWRUPREQ bits, so the DP
        // stays unpowered and every AP register reads zero.  The `0x1E` ABORT
        // that would clear the resulting sticky error arrives as `0x07`, with
        // WDERRCLR shifted out, so WDATAERR can never be cleared, and the DP
        // FAULTs every later write.
        let parity = data.count_ones() & 1;
        let mut w = BitWriter::<8>::new();
        w.push_run(true, self.turnaround + 1);
        w.push(data, 32);
        w.push(parity, 1);
        w.push_run(false, TRAILING_IDLE_CYCLES);
        let (len, nbytes) = (w.len, w.byte_len());
        let mut buf = w.buf;
        self.xfer_bits(&mut buf[..nbytes], len);

        Ok(Ack::Ok)
    }

    /// Connect every line of `port` to a driver on no pads (as `new` leaves it). In
    /// `multiprobe` that leaves out nRESET, which `Ports` owns and lends with
    /// `swap_nreset`, and a `test-swd` build leaves nRESET alone (high-Z from reset).
    pub fn connect_port(&mut self, port: &crate::config::Port) {
        connect_swclk(port.swclk);
        connect_swdio(port.swdio, port.swdio_sense);
        #[cfg(all(probe, not(feature = "multiprobe")))]
        self.connect_nreset(port);
    }

    #[cfg(all(probe, feature = "multiprobe"))]
    /// Give the driver `nreset` as the routed port's reset line, returning the one it
    /// had. The pads stay as they are, so a held reset stays held.
    pub fn swap_nreset(&mut self, nreset: Option<Flex<'static>>) -> Option<Flex<'static>> {
        core::mem::replace(&mut self.nreset, nreset)
    }

    #[cfg(all(probe, feature = "multiport"))]
    /// First half of a port switch: release every pad of `from` that `to` doesn't have
    /// in the same role, except its SWCLK, which stays driven low (`switch_swclk`).
    /// Releasing all of them before connecting any lets a pad change role between rows.
    ///
    /// Only call with no transfer in flight (the DAP mutex is held, and `xfer_bits`
    /// blocks until its burst is done).
    pub fn release_lines(&mut self, from: &crate::config::Port, to: &crate::config::Port) {
        let moves = Moves::new(from, to);
        if moves.clock {
            switch_swclk(from.swclk, OutputSignal::GPIO);
        }
        if moves.data {
            release(from.swdio);
            release(from.swdio_sense);
        }
        if moves.reset {
            // Dropping the `Flex` doesn't touch the pad, so release it explicitly.
            self.nreset = None;
            if let Some(n) = from.nreset {
                release(n);
            }
        }
    }

    #[cfg(all(probe, feature = "multiport"))]
    /// Second half of a port switch: connect `to`'s pads that `release_lines` freed.
    pub fn connect_lines(&mut self, from: &crate::config::Port, to: &crate::config::Port) {
        let moves = Moves::new(from, to);
        if moves.clock {
            switch_swclk(to.swclk, OutputSignal::FSPICLK);
        }
        if moves.data {
            connect_swdio(to.swdio, to.swdio_sense);
        }
        if moves.reset {
            self.connect_nreset(to);
        }
    }

    #[cfg(probe)]
    /// Take `port`'s nRESET pad, if it has one, open-drain and released.
    fn connect_nreset(&mut self, port: &crate::config::Port) {
        self.nreset = port.nreset.map(nreset_pad);
    }

    #[cfg(probe)]
    /// Whether the selected port has an nRESET line to drive.
    pub fn has_nreset(&self) -> bool {
        self.nreset.is_some()
    }

    #[cfg(probe)]
    /// Whether nRESET reads high (released). A port without one reads released.
    pub fn nreset_high(&self) -> bool {
        self.nreset.as_ref().is_none_or(|pad| pad.is_high())
    }

    #[cfg(probe)]
    /// The lines' levels as `DAP_SWJ_Pins` reports them, for `port`, the row on the
    /// wire: nRESET (bit 7) from its pad, SWDIO (bit 1) from the sense pad, and SWCLK
    /// (bit 0) as 0, its level between bursts.
    pub fn pins(&self, port: &crate::config::Port) -> u8 {
        (self.nreset_high() as u8) << 7 | (pad_high(port.swdio_sense) as u8) << 1
    }

    #[cfg(probe)]
    /// Assert NRESET (active-low). Nothing happens on a port without one.
    pub fn reset_assert(&mut self) {
        if let Some(nreset) = &mut self.nreset {
            nreset.set_low();
        }
    }

    #[cfg(probe)]
    /// Deassert NRESET.
    pub fn reset_deassert(&mut self) {
        if let Some(nreset) = &mut self.nreset {
            nreset.set_high();
        }
    }
}

/// Which line groups change between two port rows. SWDIO and its sense pad move
/// together, since either may be the other's pad. nRESET never moves in `multiprobe`,
/// where each port keeps its own (see `swap_nreset`).
#[cfg(all(probe, feature = "multiport"))]
struct Moves {
    clock: bool,
    data: bool,
    reset: bool,
}

#[cfg(all(probe, feature = "multiport"))]
impl Moves {
    fn new(from: &crate::config::Port, to: &crate::config::Port) -> Self {
        Self {
            clock: from.swclk != to.swclk,
            data: from.swdio != to.swdio || from.swdio_sense != to.swdio_sense,
            reset: !cfg!(feature = "multiprobe") && from.nreset != to.nreset,
        }
    }
}

/// Return pad `n` to a plain GPIO with output and input off (high-Z). Going through
/// `Flex::new` matters: it detaches any peripheral output, which leaves output enable
/// under the peripheral's control, so clearing output enable alone wouldn't free it.
#[cfg(all(probe, feature = "multiport"))]
fn release(n: u8) {
    // SAFETY: as in `connect_swclk`.
    let _ = Flex::new(unsafe { AnyPin::steal(n) });
}

/// Make nRESET pad `n` open-drain and released, with its input on so `nreset_high`
/// can read it.
///
/// nRESET is OPEN-DRAIN, like SWDIO: asserting pulls low, deasserting releases to
/// high-Z and lets the target's own pull-up raise it. Never drive it high.
/// Push-pull here would mean the probe actively sources 3.3 V into the target's
/// reset net, which (a) back-powers an unpowered target through that pin, so it
/// cannot get a clean power-on reset when it is plugged back in, and (b) shorts an
/// ESP32 output straight to ground the moment someone presses a board reset
/// button, since those tie the reset net to GND (the Pico's RUN button does
/// exactly this). The pad's internal pull-up stays off: the line is the board's.
#[cfg(probe)]
pub fn nreset_pad(n: u8) -> Flex<'static> {
    // SAFETY: only a `PORTS` row's nRESET pad is passed, and the table's compile checks
    // give it to that row's role alone (one port only in `multiprobe`, which keeps one
    // `Flex` per port), so nothing else holds it.
    let mut pad = Flex::new(unsafe { AnyPin::steal(n) });
    pad.apply_output_config(&OutputConfig::default().with_drive_mode(DriveMode::OpenDrain));
    pad.set_high();
    pad.set_output_enable(true);
    pad.set_input_enable(true);
    pad
}

/// Whether pad `n`'s input reads high, without touching its configuration (which
/// taking it as a `Flex` would reset). Reads 0 if its input isn't enabled.
#[cfg(probe)]
fn pad_high(n: u8) -> bool {
    let gpio = esp_hal::peripherals::GPIO::regs();
    let bits = if n < 32 {
        gpio.in_().read().bits() >> n
    } else {
        gpio.in1().read().bits() >> (n - 32)
    };
    bits & 1 != 0
}

/// Move SWCLK pad `n`, a GPIO-matrix output, between SPI2's clock (`FSPICLK`) and its
/// own GPIO_OUT bit held low (`GPIO`), by rewriting only its output select. FSPICLK idles
/// low between bursts (SPI mode 0), so the pad is driven low throughout. Going through
/// `Flex::new` instead floats it for about a microsecond, and a board that pulls SWCLK up
/// (the RP2040) can see that as a clock edge: one with SWDIO high reads as a start bit
/// and desyncs its DP. Only call it for a pad `connect_swclk` or `Ports::new` already
/// made an output.
#[cfg(all(probe, feature = "multiport"))]
fn switch_swclk(n: u8, signal: OutputSignal) {
    let gpio = esp_hal::peripherals::GPIO::regs();
    let bit = 1 << (n % 32);
    // SAFETY: write-1-to-set/clear registers touching only pad `n`'s bit, and its own
    // output select; `n` is a `PORTS` SWCLK pad, which nothing else uses.
    unsafe {
        if n < 32 {
            gpio.out_w1tc().write(|w| w.bits(bit));
            gpio.enable_w1ts().write(|w| w.bits(bit));
        } else {
            gpio.out1_w1tc().write(|w| w.bits(bit));
            gpio.enable1_w1ts().write(|w| w.bits(bit));
        }
        gpio.func_out_sel_cfg(n as usize).write(|w| {
            w.out_sel().bits(signal as u16);
            w.oen_sel().set_bit()
        });
    }
}

/// Connect SPI2's clock to pad `n`: push-pull, idling low (SPI mode 0).
///
/// Every connection here forces the GPIO matrix. An SPI2 IO MUX pad (GPIO 11/12/13,
/// 35/36/37) would otherwise bypass it silently, which is a different signal path from
/// the one the burst framing was measured on.
fn connect_swclk(n: u8) {
    // SAFETY: only pads of `PORTS` rows are ever connected or released (the driver
    // starts on none), and the table's compile checks (`pins.rs`) give each of those
    // GPIOs one role and keep them off every other pin the probe uses, so nothing else
    // holds it.
    let mut pad = Flex::new(unsafe { AnyPin::steal(n) });
    pad.apply_output_config(&OutputConfig::default());
    pad.set_low();
    pad.set_output_enable(true);
    let pad = pad.into_peripheral_output().with_gpio_matrix_forced(true);
    esp_hal::gpio::OutputSignal::FSPICLK.connect_to(&pad);
}

/// Connect SPI2's MOSI to pad `swdio` and its MISO to pad `sense`, which may be the
/// same pad.
///
/// SWDIO is made open-drain before SPI2 gets it, so the line is never driven high:
/// `Spi::with_mosi` can't be used here, since it applies a push-pull config first.
fn connect_swdio(swdio: u8, sense: u8) {
    // SAFETY: as in `connect_swclk`.
    let mut pad = Flex::new(unsafe { AnyPin::steal(swdio) });
    pad.apply_output_config(&OutputConfig::default().with_drive_mode(DriveMode::OpenDrain));
    pad.set_high();
    pad.set_output_enable(true);
    if sense == swdio {
        pad.apply_input_config(&InputConfig::default());
        let input = pad.peripheral_input().with_gpio_matrix_forced(true);
        esp_hal::gpio::InputSignal::FSPIQ.connect_to(&input);
    } else {
        // SAFETY: as in `connect_swclk`.
        let mut sense = Flex::new(unsafe { AnyPin::steal(sense) });
        sense.apply_input_config(&InputConfig::default());
        let input = sense.peripheral_input().with_gpio_matrix_forced(true);
        esp_hal::gpio::InputSignal::FSPIQ.connect_to(&input);
    }
    let pad = pad.into_peripheral_output().with_gpio_matrix_forced(true);
    esp_hal::gpio::OutputSignal::FSPID.connect_to(&pad);
}
