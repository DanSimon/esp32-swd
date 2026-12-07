//! SWD driver implemented over the ESP32-S3 SPI peripheral, plus the shared
//! SWD protocol types (`Ack`, `Request`) used across the DAP layer. It connects SPI2
//! and nRESET to a port row's pads (`config::PORTS`) and, with `multiport`, moves them
//! between rows.

// Wire protocol: ARM IHI0031 (ADIv5) §B4. The wiring, the SPI mode, the two-burst framing
// with its ±1 turnarounds, and why the data phase follows only an OK ACK are in
// docs/swd-driver.md; read it before changing any burst here.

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
    /// Returns the 8-bit wire request: START(1), APnDP, RnW, `A[2]`, `A[3]`, parity,
    /// STOP(0), PARK(1).
    pub fn encode(&self) -> u8 {
        let apndp = self.apndp as u8;
        let rnw = self.rnw as u8;
        let a2 = self.addr & 1;
        let a3 = (self.addr >> 1) & 1;
        let parity = (apndp ^ rnw ^ a2 ^ a3) & 1;
        0x81 | (apndp << 1) | (rnw << 2) | (a2 << 3) | (a3 << 4) | (parity << 5)
    }
}

/// Returns the SPI configuration for the SWD wire format at `freq_hz`: mode 0, LSB-first.
///
/// Mode 0 presents each bit before its clock edge, so a burst's first and last bits arrive
/// like any other. Not mode 1: it mostly works, but loses the edge bits of any sequence
/// that spans a burst boundary (see docs/swd-driver.md#transfers).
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

/// Returns the SWD clock a request for `hz` gets: the fastest SPI2 can make at or below
/// `min(hz, MAX_CLOCK_HZ)`, or `MIN_CLOCK_HZ` for a request below that.
///
/// esp-hal's own divider search picks the nearest speed, which can be faster than asked;
/// handed a speed this returns, it lands on it exactly.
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

/// Idle cycles, SWDIO driven low, clocked after every transfer.
const TRAILING_IDLE_CYCLES: usize = 2;

/// SWD driver backed by SPI2 (full-duplex, Mode 0, LSB-first).
pub struct SwdDriver {
    // Owns SPI2; only the byte-aligned `xfer` and clock changes go through it, and
    // `xfer_bits` programs the peripheral directly.
    spi: Spi<'static, Blocking>,
    /// Open-drain nRESET, if the port on the wire has one, with its input on so its
    /// level can be read (`nreset_pad`); without it the target can only be reset over
    /// SWD. A `test-swd` build never resets.
    #[cfg(probe)]
    nreset: Option<Flex<'static>>,
    /// Turnaround period in clock cycles (1..=4), from `DAP_SWD_Configure`.
    turnaround: usize,
    /// Clock a dummy data phase after a WAIT or FAULT ACK (`DAP_SWD_Configure` bit 2).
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

    /// Returns the bytes needed to hold `len` bits.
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
    /// Builds the driver over SPI2 at `SWD_DEFAULT_FREQ_HZ`, on no pads and with no nRESET.
    /// `connect_port` puts it on a port row.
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
    /// Runs the clock at `hz`, a speed `clock_for` returned. Reprograms SPI2 only when the
    /// speed changes, so applying a session's clock before every command is free.
    pub fn set_clock(&mut self, hz: u32) {
        // `apply_config` rewrites only the clock, bit order and mode bits, and `xfer_bits`
        // sets its framing bits before every burst, so neither disturbs the other.
        if hz != self.clock_hz {
            // Only fails for a speed outside SPI2's range, which `clock_for` never gives.
            let _ = self.spi.apply_config(&spi_config(hz));
            self.clock_hz = hz;
        }
    }

    #[cfg(probe)]
    /// Applies a `DAP_SWD_Configure` byte: `bits[1:0]` = turnaround period - 1, `bit[2]` =
    /// always generate a data phase, even after WAIT or FAULT.
    pub fn configure(&mut self, cfg: u8) {
        self.turnaround = (cfg & 0x03) as usize + 1;
        self.data_phase = (cfg & 0x04) != 0;
    }

    // Sends `buf` on MOSI and overwrites it with MISO. Byte-granular, so only for
    // whole-byte sequences (`jtag_to_swd`).
    #[inline]
    fn xfer(&mut self, buf: &mut [u8]) {
        let _ = self.spi.transfer(buf);
    }

    // Full-duplex transfer of exactly `bit_count` bits (at most 512): TX from `buf`, RX
    // overwrites it. Programs SPI2's MS_DLEN and W0..W15 directly, since esp-hal's
    // byte-granular `transfer` would clock up to 7 extra edges into a sequence. Every
    // `spi.transfer()` reprograms both, so this doesn't disturb the esp-hal driver.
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

    /// Sends the JTAG-to-SWD switch (ARM IHI0031 §B4.3.3): line reset, 0xE79E, line reset,
    /// 8 idle clocks. For the poll task and `test-swd`; a host sends its own through
    /// `DAP_SWJ_Sequence`.
    pub fn jtag_to_swd(&mut self) {
        let mut buf: [u8; 17] = [
            0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, // line reset (56 bits)
            0x9E, 0xE7, // 0xE79E LSB-first
            0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, // line reset (56 bits)
            0x00, // 8 idle clocks
        ];
        self.xfer(&mut buf);
    }

    #[cfg(probe)]
    /// Wakes a dormant SWD multidrop DP and selects the one whose TARGETID is `targetsel`
    /// (ARM IHI0031 §B4.3.4-5), leaving the wire ready for a DPIDR read. Sends the same bits
    /// as probe-rs; only the poll task needs it.
    ///
    /// TARGETSEL goes out as a raw sequence with its ACK phase released: no DP drives that
    /// ACK, so a transfer would stop at it.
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
    /// Drives `bit_count` bits of `data` (LSB-first per byte) on SWDIO, clocking exactly
    /// `bit_count` edges.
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
    /// Captures `bit_count` bits from SWDIO into `out` (LSB-first per byte), clocking
    /// exactly `bit_count` edges with the line released. Bits past `bit_count` in the last
    /// byte aren't meaningful.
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

    /// Clocks phase A (request, turnaround, ACK) with the line released after the request,
    /// and returns the raw 3-bit ACK.
    // One edge short of nominal (`turnaround - 1`), so the read data phase lands at index 0
    // of the next burst; `write` adds the edge back. Measured, not derived: see
    // docs/swd-driver.md#burst-framing-the-1-turnarounds.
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

    /// Clocks `released` cycles with SWDIO high-Z, then `low` cycles driven low, closing out
    /// a transfer that has no data phase.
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

    /// Closes out a transfer whose ACK was not OK, with a dummy data phase if one is
    /// configured. `rnw` says who would have driven the data phase.
    fn abandon(&mut self, rnw: bool) {
        let dummy = if self.data_phase { 33 } else { 0 };
        if rnw {
            // Target would have driven the data; the turnaround follows it.
            self.xfer_tail(dummy + self.turnaround, TRAILING_IDLE_CYCLES);
        } else {
            // Turnaround back to the host, then the host's dummy data phase, driven low so
            // it can't look like a start bit.
            self.xfer_tail(self.turnaround, dummy + TRAILING_IDLE_CYCLES);
        }
    }

    /// Runs an SWD read. Returns the ACK and, on OK, the data; `Err` holds an invalid raw
    /// ACK, or `0xFF` for a data parity mismatch.
    pub fn read(&mut self, req: Request) -> Result<(Ack, u32), u8> {
        let ack_val = self.xfer_request(req);
        let ack = match ack_val {
            0b001 => Ack::Ok,
            0b010 => Ack::Wait,
            0b100 => Ack::Fault,
            _ => {
                // The target may be mid-transaction: back off a whole data phase and
                // turnaround so the line is parked before the caller retries.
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

    /// Runs an SWD write. Returns the ACK; `Err` holds an invalid raw ACK.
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

        // One edge longer than nominal (`turnaround + 1`), making up the edge phase A
        // left out. Measured, not derived; a short gap shifts the data and wedges the DP
        // in a way that hides its cause: see docs/swd-driver.md#burst-framing-the-1-turnarounds.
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

    /// Connects a driver on no pads (as `new` leaves it) to every line of `port`, except
    /// nRESET with more than one interface (`Ports` owns it and lends it with
    /// `swap_nreset`) and in a `test-swd` build (left high-Z from reset).
    pub fn connect_port(&mut self, port: &crate::config::Port) {
        connect_swclk(port.swclk);
        connect_swdio(port.swdio, port.swdio_sense);
        #[cfg(probe)]
        if !crate::config::MULTI_INTERFACE {
            self.connect_nreset(port);
        }
    }

    #[cfg(all(probe, feature = "multiport"))]
    /// Gives the driver `nreset` as the routed port's reset line, returning the one it
    /// had. The pads stay as they are, so a held reset stays held.
    pub fn swap_nreset(&mut self, nreset: Option<Flex<'static>>) -> Option<Flex<'static>> {
        core::mem::replace(&mut self.nreset, nreset)
    }

    #[cfg(all(probe, feature = "multiport"))]
    /// Releases every pad of `from` that `to` doesn't have in the same role, as the first
    /// half of a port switch; a moving SWCLK stays driven low (`switch_swclk`). Releasing
    /// all of them before connecting any lets a pad change role between rows.
    ///
    /// Call only with no transfer in flight (the DAP mutex held; `xfer_bits` blocks until
    /// its burst is done).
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
    /// Connects the pads of `to` that `release_lines` freed, completing a port switch.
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
    /// Takes `port`'s nRESET pad, if it has one, open-drain and released.
    fn connect_nreset(&mut self, port: &crate::config::Port) {
        self.nreset = port.nreset.map(nreset_pad);
    }

    #[cfg(probe)]
    /// Returns whether the port on the wire has an nRESET line.
    pub fn has_nreset(&self) -> bool {
        self.nreset.is_some()
    }

    #[cfg(probe)]
    /// Returns whether nRESET reads high (released); true on a port without one.
    pub fn nreset_high(&self) -> bool {
        self.nreset.as_ref().is_none_or(|pad| pad.is_high())
    }

    #[cfg(probe)]
    /// Returns the `DAP_SWJ_Pins` levels of `port`, the row on the wire: nRESET (bit 7)
    /// from its pad, SWDIO (bit 1) from the sense pad, and SWCLK (bit 0) as 0, its level
    /// between bursts.
    pub fn pins(&self, port: &crate::config::Port) -> u8 {
        (self.nreset_high() as u8) << 7 | (pad_high(port.swdio_sense) as u8) << 1
    }

    #[cfg(probe)]
    /// Asserts nRESET (drives it low). Does nothing on a port without one.
    pub fn reset_assert(&mut self) {
        if let Some(nreset) = &mut self.nreset {
            nreset.set_low();
        }
    }

    #[cfg(probe)]
    /// Releases nRESET. Does nothing on a port without one.
    pub fn reset_deassert(&mut self) {
        if let Some(nreset) = &mut self.nreset {
            nreset.set_high();
        }
    }
}

/// Which line groups change between two port rows. SWDIO and its sense pad move
/// together, since either may be the other's pad. nRESET never moves with more than one
/// interface, where each port keeps its own (see `swap_nreset`).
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
            reset: !crate::config::MULTI_INTERFACE && from.nreset != to.nreset,
        }
    }
}

/// Returns pad `n` to a plain GPIO with output and input off (high-Z). Needs `Flex::new`,
/// which detaches any peripheral output: while attached, the peripheral controls output
/// enable, so clearing it alone wouldn't free the pad.
#[cfg(all(probe, feature = "multiport"))]
fn release(n: u8) {
    // SAFETY: as in `connect_swclk`.
    let _ = Flex::new(unsafe { AnyPin::steal(n) });
}

/// Makes nRESET pad `n` open-drain and released, with its input on so `nreset_high` can
/// read it.
///
/// Never push-pull: the target's own pull-up raises the line, and driving it high
/// back-powers or shorts the target (see docs/hardware.md#nreset). The internal pull-up
/// stays off, since the line belongs to the board.
#[cfg(probe)]
pub fn nreset_pad(n: u8) -> Flex<'static> {
    // SAFETY: only a `PORTS` row's nRESET pad is passed, and the table's compile checks
    // give it to that row's role alone (one port only with more than one interface, where
    // `Ports` keeps one `Flex` per port), so nothing else holds it.
    let mut pad = Flex::new(unsafe { AnyPin::steal(n) });
    pad.apply_output_config(&OutputConfig::default().with_drive_mode(DriveMode::OpenDrain));
    pad.set_high();
    pad.set_output_enable(true);
    pad.set_input_enable(true);
    pad
}

/// Returns whether pad `n`'s input reads high, leaving its configuration alone (taking it
/// as a `Flex` would reset it). False if its input isn't enabled.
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

/// Moves SWCLK pad `n`, a GPIO-matrix output, between SPI2's clock (`FSPICLK`) and its own
/// GPIO_OUT bit held low (`GPIO`) by rewriting only its output select, so the pad is
/// driven low throughout. Not `Flex::new`: it floats the pad, which a board that pulls
/// SWCLK up sees as an edge (see docs/multiport.md#wiring). Call only for a pad
/// `connect_swclk` or `Ports::new` already made an output.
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

/// Connects SPI2's clock to pad `n`: push-pull, idling low (SPI mode 0).
///
/// Every connection here forces the GPIO matrix, the path the burst framing was measured
/// on (see docs/swd-driver.md#wiring-and-pads).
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

/// Connects SPI2's MOSI to pad `swdio` and its MISO to pad `sense`, which may be the same
/// pad.
///
/// SWDIO is made open-drain before SPI2 gets it, so the line is never driven high. Not
/// `Spi::with_mosi`: it applies a push-pull config first.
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
