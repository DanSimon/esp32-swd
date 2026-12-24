//! CMSIS-DAP command parsing and dispatch: request/response IDs and the handlers
//! that service each supported DAP command.

/// CMSIS-DAP command IDs this firmware implements; `dispatch` answers any other with
/// `DAP_ERROR`.
pub mod id {
    pub const DAP_INFO: u8 = 0x00;
    pub const DAP_HOST_STATUS: u8 = 0x01;
    pub const DAP_CONNECT: u8 = 0x02;
    pub const DAP_DISCONNECT: u8 = 0x03;
    pub const DAP_TRANSFER_CONFIGURE: u8 = 0x04;
    pub const DAP_TRANSFER: u8 = 0x05;
    pub const DAP_TRANSFER_BLOCK: u8 = 0x06;
    pub const DAP_WRITE_ABORT: u8 = 0x08;
    pub const DAP_DELAY: u8 = 0x09;
    pub const DAP_RESET_TARGET: u8 = 0x0A;
    pub const DAP_SWJ_PINS: u8 = 0x10;
    pub const DAP_SWJ_CLOCK: u8 = 0x11;
    pub const DAP_SWJ_SEQUENCE: u8 = 0x12;
    pub const DAP_SWD_CONFIGURE: u8 = 0x13;
    pub const DAP_SWD_SEQUENCE: u8 = 0x1D;
    /// Vendor-specific: reboot the probe into firmware-update mode.
    pub const DAP_VENDOR0: u8 = 0x80;
    /// Vendor-specific: report the target ports and every interface's route.
    pub const DAP_VENDOR1: u8 = 0x81;
    /// Vendor-specific: route the asking interface to a target port.
    pub const DAP_VENDOR2: u8 = 0x82;
    /// Vendor-specific: report the probe's features and target state.
    pub const DAP_VENDOR3: u8 = 0x83;
    /// Vendor-specific: report the current monitor's latest reading.
    pub const DAP_VENDOR4: u8 = 0x84;
    /// Vendor-specific: switch the background poll off or on, per port.
    pub const DAP_VENDOR5: u8 = 0x85;
}

/// The packet size `DAP_Info` reports: the most a request or response may hold.
pub const PACKET_SIZE: usize = 512;

pub type DapResponse = heapless::Vec<u8, PACKET_SIZE>;

/// Status byte: done.
const DAP_OK: u8 = 0x00;
/// Status byte: failed, unknown or malformed.
const DAP_ERROR: u8 = 0xFF;
/// `DAP_Transfer`/`DAP_TransferBlock` response bit 3: protocol error (a parity
/// mismatch, or a request this firmware won't run).
const XFER_PROTOCOL_ERROR: u8 = 0x08;
/// `DAP_Transfer`/`DAP_TransferBlock` response: the last transfer ACKed OK.
const XFER_OK: u8 = 0x01;
/// `DAP_Transfer` request bits this firmware doesn't implement: value match (4),
/// match mask (5) and timestamp (7). A request with any of them set ends the command.
const XFER_UNSUPPORTED: u8 = 0x10 | 0x20 | 0x80;

/// Returns whether `buf` holds a whole request. The USB loop asks after every full 64-byte
/// frame, since hosts send no ZLP to end a request that fills its last frame.
pub fn request_complete(buf: &[u8]) -> bool {
    request_len(buf).is_some_and(|len| len <= buf.len())
}

/// Returns the length of the request at the start of `buf`, or `None` if `buf` ends
/// before the length is known. An unimplemented command counts as whatever is buffered,
/// since it gets `DAP_ERROR` anyway.
fn request_len(buf: &[u8]) -> Option<usize> {
    let at = |i: usize| buf.get(i).copied().map(usize::from);
    Some(match *buf.first()? {
        id::DAP_DISCONNECT
        | id::DAP_RESET_TARGET
        | id::DAP_VENDOR0
        | id::DAP_VENDOR1
        | id::DAP_VENDOR3
        | id::DAP_VENDOR4 => 1,
        id::DAP_INFO | id::DAP_CONNECT | id::DAP_SWD_CONFIGURE | id::DAP_VENDOR2 => 2,
        id::DAP_HOST_STATUS | id::DAP_DELAY | id::DAP_VENDOR5 => 3,
        id::DAP_SWJ_CLOCK => 5,
        id::DAP_TRANSFER_CONFIGURE | id::DAP_WRITE_ABORT => 6,
        id::DAP_SWJ_PINS => 7,
        id::DAP_SWJ_SEQUENCE => {
            let bits = match at(1)? {
                0 => 256,
                n => n,
            };
            2 + bits.div_ceil(8)
        }
        id::DAP_TRANSFER => {
            let mut len = 3;
            for _ in 0..at(2)? {
                let req = at(len)?;
                len += 1;
                // Writes carry their value, and so do value-match reads (bit 4).
                if req & 0x02 == 0 || req & 0x10 != 0 {
                    len += 4;
                }
            }
            len
        }
        id::DAP_TRANSFER_BLOCK => {
            let count = at(2)? | at(3)? << 8;
            let rnw = at(4)? & 0x02 != 0;
            5 + if rnw { 0 } else { 4 * count }
        }
        id::DAP_SWD_SEQUENCE => {
            let mut len = 2;
            for _ in 0..at(1)? {
                let info = at(len)?;
                len += 1;
                // Output sequences carry their data; input ones don't.
                if info & 0x80 == 0 {
                    let cycles = match info & 0x3F {
                        0 => 64,
                        n => n,
                    };
                    len += cycles.div_ceil(8);
                }
            }
            len
        }
        _ => buf.len(),
    })
}

/// What one command runs against: its interface's session, the shared wire (already
/// routed to the session's port), and the probe's serial.
pub struct Ctx<'a> {
    /// The USB interface the request came in on, the index of `session`.
    pub interface: usize,
    pub session: &'a mut super::PortSession,
    pub wire: &'a mut super::Wire,
    pub serial: &'static str,
}

/// Runs one non-empty CMSIS-DAP request. Returns `true` if the caller should enter
/// bootloader mode after responding.
///
/// A request shorter than its own length runs nothing and gets `refuse_short`'s answer,
/// so every handler can index its request's bytes directly.
pub fn dispatch(packet: &[u8], response: &mut DapResponse, ctx: &mut Ctx<'_>) -> bool {
    let cmd_id = packet[0];
    response.push(cmd_id).ok();
    if !request_complete(packet) {
        refuse_short(cmd_id, response, ctx);
        return false;
    }

    match cmd_id {
        id::DAP_INFO => cmd_info(packet, response, ctx),
        id::DAP_HOST_STATUS => cmd_host_status(response),
        id::DAP_CONNECT => cmd_connect(packet, response, ctx),
        id::DAP_DISCONNECT => cmd_disconnect(response, ctx),
        id::DAP_TRANSFER_CONFIGURE => cmd_transfer_configure(packet, response, ctx),
        id::DAP_TRANSFER => cmd_transfer(packet, response, ctx),
        id::DAP_TRANSFER_BLOCK => cmd_transfer_block(packet, response, ctx),
        id::DAP_WRITE_ABORT => cmd_write_abort(packet, response, ctx),
        id::DAP_DELAY => cmd_delay(packet, response),
        id::DAP_RESET_TARGET => cmd_reset_target(response, ctx),
        id::DAP_SWJ_PINS => cmd_swj_pins(packet, response, ctx),
        id::DAP_SWJ_CLOCK => cmd_swj_clock(packet, response, ctx),
        id::DAP_SWJ_SEQUENCE => cmd_swj_sequence(packet, response, ctx),
        id::DAP_SWD_CONFIGURE => cmd_swd_configure(packet, response, ctx),
        id::DAP_SWD_SEQUENCE => cmd_swd_sequence(packet, response, ctx),
        id::DAP_VENDOR0 => return cmd_enter_bootloader(response),
        id::DAP_VENDOR1 => cmd_port_info(response, ctx),
        id::DAP_VENDOR2 => cmd_port_select(packet, response, ctx),
        id::DAP_VENDOR3 => cmd_status(response, ctx),
        id::DAP_VENDOR4 => cmd_current(response),
        id::DAP_VENDOR5 => cmd_polling(packet, response, ctx),
        _ => {
            response.push(DAP_ERROR).ok(); // not implemented
        }
    }
    false
}

/// Answers a request cut short with its command's smallest valid response: `DAP_ERROR`,
/// or for a command whose answer has no status byte, one that says nothing was done.
fn refuse_short(cmd_id: u8, response: &mut DapResponse, ctx: &Ctx<'_>) {
    let pins = [swj_pins_levels(ctx)];
    let rest: &[u8] = match cmd_id {
        id::DAP_INFO => &[0],    // no data
        id::DAP_CONNECT => &[0], // not connected
        id::DAP_TRANSFER => &[0, XFER_PROTOCOL_ERROR],
        id::DAP_TRANSFER_BLOCK => &[0, 0, XFER_PROTOCOL_ERROR],
        id::DAP_SWJ_PINS => &pins,
        _ => &[DAP_ERROR],
    };
    response.extend_from_slice(rest).ok();
}

fn le32(packet: &[u8], at: usize) -> u32 {
    u32::from_le_bytes([packet[at], packet[at + 1], packet[at + 2], packet[at + 3]])
}

fn cmd_info(packet: &[u8], response: &mut DapResponse, ctx: &Ctx<'_>) {
    match packet[1] {
        0x01 => push_str(response, "esp32-swd"),          // vendor
        0x02 => push_str(response, "ESP32-S3 CMSIS-DAP"), // product
        0x03 => push_str(response, ctx.serial),           // serial
        0x04 => push_str(response, "2.1.0"),              // CMSIS-DAP protocol version
        0x09 => push_str(response, env!("CARGO_PKG_VERSION")), // firmware version
        // Capabilities: SWD only
        0xF0 => {
            response.push(1).ok();
            response.push(0x01).ok();
        }
        // Max packet count
        0xFE => {
            response.push(1).ok();
            response.push(1).ok();
        }
        // Max packet size, little-endian
        0xFF => {
            response.push(2).ok();
            response
                .extend_from_slice(&(PACKET_SIZE as u16).to_le_bytes())
                .ok();
        }
        _ => {
            response.push(0).ok();
        }
    }
}

fn push_str(response: &mut DapResponse, s: &str) {
    let bytes = s.as_bytes();
    response.push(bytes.len() as u8).ok();
    for &b in bytes {
        response.push(b).ok();
    }
}

fn cmd_host_status(response: &mut DapResponse) {
    response.push(DAP_OK).ok();
}

fn cmd_connect(packet: &[u8], response: &mut DapResponse, ctx: &mut Ctx<'_>) {
    if packet[1] == 2 {
        // JTAG not supported
        response.push(0).ok();
        return;
    }
    // As in the reference firmware: a host killed while holding reset sends no
    // DAP_Disconnect, so the next one to connect gets the board out of reset. Hosts
    // connect before asserting reset, so connect under reset still works.
    ctx.wire.adiv5.swd.reset_deassert();
    ctx.session.connected = true;
    response.push(1).ok(); // 1 = SWD
}

fn cmd_disconnect(response: &mut DapResponse, ctx: &mut Ctx<'_>) {
    ctx.session.end(&mut ctx.wire.adiv5.swd);
    response.push(DAP_OK).ok();
}

fn cmd_transfer_configure(packet: &[u8], response: &mut DapResponse, ctx: &mut Ctx<'_>) {
    // Bytes 4-5, the match retry count, are ignored: value match isn't implemented.
    ctx.session.idle_cycles = packet[1];
    ctx.session.wait_retry_count = u16::from_le_bytes([packet[2], packet[3]]);
    response.push(DAP_OK).ok();
}

/// Maps an `SwdDriver` transfer error to a CMSIS-DAP transfer response byte.
///
/// Only a parity mismatch (`0xFF`) is a protocol error. An invalid ACK passes through
/// raw, as in the reference firmware, so a silent target reads `0b111`, NO_ACK, and a
/// deselected multidrop DP doesn't look like a broken wire.
fn err_resp(e: u8) -> u8 {
    if e == 0xFF {
        XFER_PROTOCOL_ERROR
    } else {
        e & 0x07
    }
}

/// How long a transfer packet may keep retrying WAITs, from when it starts. Must stay
/// under the 5 s watchdog, since a packet runs without an await (see
/// docs/cmsis-dap.md#behavior).
const PACKET_WAIT_LIMIT: esp_hal::time::Duration = esp_hal::time::Duration::from_secs(3);

fn wait_deadline() -> esp_hal::time::Instant {
    esp_hal::time::Instant::now() + PACKET_WAIT_LIMIT
}

/// Runs an SWD read, reissued up to `retries` more times while the target ACKs WAIT, and
/// only until `deadline`, after which the WAIT stands.
///
/// Every read goes through here, the RDBUFF that collects a posted AP read included: it
/// is the RDBUFF that sees the WAIT when the bus is stalled.
fn read_retry(
    swd: &mut swd_client::SwdDriver,
    req: swd_client::Request,
    retries: u16,
    deadline: esp_hal::time::Instant,
) -> Result<(swd_client::Ack, u32), u8> {
    let mut r = swd.read(req);
    for _ in 0..retries {
        if !matches!(r, Ok((swd_client::Ack::Wait, _))) || esp_hal::time::Instant::now() >= deadline
        {
            break;
        }
        r = swd.read(req);
    }
    r
}

/// Runs an SWD write, retried on WAIT as `read_retry`.
fn write_retry(
    swd: &mut swd_client::SwdDriver,
    req: swd_client::Request,
    data: u32,
    retries: u16,
    deadline: esp_hal::time::Instant,
) -> Result<swd_client::Ack, u8> {
    let mut r = swd.write(req, data);
    for _ in 0..retries {
        if !matches!(r, Ok(swd_client::Ack::Wait)) || esp_hal::time::Instant::now() >= deadline {
            break;
        }
        r = swd.write(req, data);
    }
    r
}

/// Runs the request's transfers in order, stopping at the first that fails.
///
/// A request that ends in a write ends with an RDBUFF read, whose ACK becomes its status
/// (the count stays the transfers done): a write ACKs OK before the access completes, so
/// its WAIT or FAULT would otherwise surface on a later request, or never.
fn cmd_transfer(packet: &[u8], response: &mut DapResponse, ctx: &mut Ctx<'_>) {
    use swd_client::{Ack, Request};

    crate::led::note_transfer(ctx.wire.port());
    let count = packet[2];
    let retry_max = ctx.session.wait_retry_count;
    let deadline = wait_deadline();
    let mut offset = 3usize;
    let mut completed = 0u8;
    let mut last_resp = 0u8;
    let mut check_write = false;

    // Reserve [completed, response], backfilled once the read data follows them.
    let hdr = response.len();
    response.push(0).ok();
    response.push(0).ok();

    'xfers: for _ in 0..count {
        let req_byte = packet[offset];
        offset += 1;

        // Refused rather than run as a plain transfer: a match read's 4 match bytes
        // follow it, and a match-mask write would reach the register.
        if req_byte & XFER_UNSUPPORTED != 0 {
            last_resp = XFER_PROTOCOL_ERROR;
            break;
        }

        let apndp = (req_byte & 0x01) != 0;
        let rnw = (req_byte & 0x02) != 0;
        let addr = (req_byte >> 2) & 0x03;
        let req = Request { apndp, rnw, addr };

        if rnw {
            // Stop before a read whose word won't fit: the host sees `completed < count`
            // and retries the rest, rather than losing a read that ran.
            if response.len() + 4 > response.capacity() {
                break;
            }
            match read_retry(&mut ctx.wire.adiv5.swd, req, retry_max, deadline) {
                Ok((Ack::Ok, posted)) => {
                    // AP reads are posted: RDBUFF holds this read's value.
                    let data = if apndp {
                        match read_retry(&mut ctx.wire.adiv5.swd, RDBUFF, retry_max, deadline) {
                            Ok((Ack::Ok, d)) => d,
                            Ok((ack, _)) => {
                                last_resp = ack as u8;
                                break 'xfers;
                            }
                            Err(e) => {
                                last_resp = err_resp(e);
                                break 'xfers;
                            }
                        }
                    } else {
                        posted
                    };
                    last_resp = XFER_OK;
                    completed += 1;
                    check_write = false;
                    response.extend_from_slice(&data.to_le_bytes()).ok();
                }
                Ok((ack, _)) => {
                    last_resp = ack as u8;
                    break 'xfers;
                }
                Err(e) => {
                    last_resp = err_resp(e);
                    break 'xfers;
                }
            }
        } else {
            let data = le32(packet, offset);
            offset += 4;

            match write_retry(&mut ctx.wire.adiv5.swd, req, data, retry_max, deadline) {
                Ok(Ack::Ok) => {
                    last_resp = XFER_OK;
                    completed += 1;
                    check_write = true;
                }
                Ok(ack) => {
                    last_resp = ack as u8;
                    break 'xfers;
                }
                Err(e) => {
                    last_resp = err_resp(e);
                    break 'xfers;
                }
            }
        }
    }

    if last_resp == XFER_OK && check_write {
        last_resp = match read_retry(&mut ctx.wire.adiv5.swd, RDBUFF, retry_max, deadline) {
            Ok((ack, _)) => ack as u8,
            Err(e) => err_resp(e),
        };
    }

    response[hdr] = completed;
    response[hdr + 1] = last_resp;
}

/// DP RDBUFF read, which collects a posted AP read's value.
const RDBUFF: swd_client::Request = swd_client::Request {
    apndp: false,
    rnw: true,
    addr: 3,
};

/// Runs `count` transfers to one register. AP reads go through the posted-read pipeline:
/// `count` AP reads and an RDBUFF, the first data phase discarded.
fn cmd_transfer_block(packet: &[u8], response: &mut DapResponse, ctx: &mut Ctx<'_>) {
    use swd_client::{Ack, Request};

    crate::led::note_transfer(ctx.wire.port());
    let count = u16::from_le_bytes([packet[2], packet[3]]) as usize;
    let req_byte = packet[4];
    let retry_max = ctx.session.wait_retry_count;
    let deadline = wait_deadline();

    let apndp = (req_byte & 0x01) != 0;
    let rnw = (req_byte & 0x02) != 0;
    let addr = (req_byte >> 2) & 0x03;
    let req = Request { apndp, rnw, addr };

    // Reserve [count_lo, count_hi, resp_byte]; filled in before every return.
    let hdr = response.len();
    response.push(0).ok();
    response.push(0).ok();
    response.push(0).ok();

    let mut done = 0u16;

    // Clamp a read block to what the response holds up front, so the posted-read pipeline
    // stays coherent and the host gets the real count.
    let count = if rnw {
        count.min((response.capacity() - response.len()) / 4)
    } else {
        count
    };

    macro_rules! finish {
        ($resp:expr) => {{
            response[hdr] = done as u8;
            response[hdr + 1] = (done >> 8) as u8;
            response[hdr + 2] = $resp;
            return;
        }};
    }

    if count == 0 {
        finish!(XFER_OK);
    }

    macro_rules! swd_read {
        ($req:expr) => {
            read_retry(&mut ctx.wire.adiv5.swd, $req, retry_max, deadline)
        };
    }
    macro_rules! swd_write {
        ($req:expr, $val:expr) => {
            write_retry(&mut ctx.wire.adiv5.swd, $req, $val, retry_max, deadline)
        };
    }

    if rnw {
        if apndp {
            // The first posted read's data is stale.
            match swd_read!(req) {
                Ok((Ack::Ok, _)) => {}
                Ok((ack, _)) => finish!(ack as u8),
                Err(e) => finish!(err_resp(e)),
            }
            // Each later read returns the previous word.
            for _ in 1..count {
                match swd_read!(req) {
                    Ok((Ack::Ok, d)) => {
                        response.extend_from_slice(&d.to_le_bytes()).ok();
                        done += 1;
                    }
                    Ok((ack, _)) => finish!(ack as u8),
                    Err(e) => finish!(err_resp(e)),
                }
            }
            // RDBUFF retrieves the last posted word.
            match swd_read!(RDBUFF) {
                Ok((Ack::Ok, d)) => {
                    response.extend_from_slice(&d.to_le_bytes()).ok();
                    done += 1;
                }
                Ok((ack, _)) => finish!(ack as u8),
                Err(e) => finish!(err_resp(e)),
            }
        } else {
            for _ in 0..count {
                match swd_read!(req) {
                    Ok((Ack::Ok, d)) => {
                        response.extend_from_slice(&d.to_le_bytes()).ok();
                        done += 1;
                    }
                    Ok((ack, _)) => finish!(ack as u8),
                    Err(e) => finish!(err_resp(e)),
                }
            }
        }
    } else {
        for i in 0..count {
            match swd_write!(req, le32(packet, 5 + 4 * i)) {
                Ok(Ack::Ok) => {
                    done += 1;
                }
                Ok(ack) => finish!(ack as u8),
                Err(e) => finish!(err_resp(e)),
            }
        }
        // The last write has only been posted: an RDBUFF read waits for it, and its
        // ACK is the block's status (see `cmd_transfer`).
        match swd_read!(RDBUFF) {
            Ok((ack, _)) => finish!(ack as u8),
            Err(e) => finish!(err_resp(e)),
        }
    }

    finish!(XFER_OK);
}

/// Writes DP ABORT. Answers `DAP_ERROR` if the write isn't ACKed OK, unlike the reference
/// firmware, so the host learns it failed.
fn cmd_write_abort(packet: &[u8], response: &mut DapResponse, ctx: &mut Ctx<'_>) {
    // Byte 1, the DAP index, only means something on a JTAG chain.
    let abort = le32(packet, 2);
    let ok = ctx
        .wire
        .adiv5
        .dp_write(swd_client::adiv5::dp::ABORT, abort)
        .is_ok();
    response.push(if ok { DAP_OK } else { DAP_ERROR }).ok();
}

fn cmd_delay(packet: &[u8], response: &mut DapResponse) {
    let delay_us = u16::from_le_bytes([packet[1], packet[2]]);
    esp_hal::delay::Delay::new().delay_micros(delay_us as u32);
    response.push(DAP_OK).ok();
}

/// Pulses nRESET. A port without one does nothing and answers Execute = 0, so the host
/// resets over SWD instead.
fn cmd_reset_target(response: &mut DapResponse, ctx: &mut Ctx<'_>) {
    let swd = &mut ctx.wire.adiv5.swd;
    let executed = swd.has_nreset();
    if executed {
        swd.reset_assert();
        esp_hal::delay::Delay::new().delay_millis(1);
        swd.reset_deassert();
    }
    response.push(DAP_OK).ok();
    response.push(executed as u8).ok();
}

/// `DAP_SWJ_Pins` bit for nRESET.
const PIN_NRESET: u8 = 0x80;
/// The longest `DAP_SWJ_Pins` wait the spec allows.
const SWJ_PINS_MAX_WAIT_US: u32 = 3_000_000;

/// Drives the selected pins, waits until they read as driven or the wait runs out, and
/// answers every pin's level. Only nRESET is driven, and only where the port has one:
/// SWCLK and SWDIO stay with SPI2 and don't hold up the wait.
fn cmd_swj_pins(packet: &[u8], response: &mut DapResponse, ctx: &mut Ctx<'_>) {
    use esp_hal::time::{Duration, Instant};

    let pin_out = packet[1];
    let pin_select = packet[2];
    let wait = Duration::from_micros(le32(packet, 3).min(SWJ_PINS_MAX_WAIT_US).into());

    let swd = &mut ctx.wire.adiv5.swd;
    if pin_select & PIN_NRESET != 0 && swd.has_nreset() {
        let release = pin_out & PIN_NRESET != 0;
        if release {
            swd.reset_deassert();
        } else {
            swd.reset_assert();
        }
        // A released line rises as fast as the board's pull-up allows.
        let start = Instant::now();
        while swd.nreset_high() != release && start.elapsed() < wait {}
    }
    response.push(swj_pins_levels(ctx)).ok();
}

/// Returns the `DAP_SWJ_Pins` levels of the port on the wire: nRESET (bit 7) from its pad,
/// SWDIO (bit 1) from the sense pad, and SWCLK (bit 0) as 0, its level between bursts.
fn swj_pins_levels(ctx: &Ctx<'_>) -> u8 {
    let swd = &ctx.wire.adiv5.swd;
    let pins = &crate::config::PORTS[ctx.wire.port()].pins;
    (swd.nreset_high() as u8) << 7 | (swd.swdio_high(pins) as u8) << 1
}

/// Sets the session's SWD clock to `swd_client::clock_for` the request, until the session ends.
/// Refuses 0, as Arm's reference firmware does.
fn cmd_swj_clock(packet: &[u8], response: &mut DapResponse, ctx: &mut Ctx<'_>) {
    let hz = le32(packet, 1);
    if hz == 0 {
        response.push(DAP_ERROR).ok();
        return;
    }
    ctx.session.swd_clock_hz = swd_client::clock_for(hz);
    ctx.wire.adiv5.swd.set_clock(ctx.session.swd_clock_hz);
    response.push(DAP_OK).ok();
}

fn cmd_swj_sequence(packet: &[u8], response: &mut DapResponse, ctx: &mut Ctx<'_>) {
    let bit_count = match packet[1] {
        0 => 256usize,
        n => n as usize,
    };
    ctx.wire
        .adiv5
        .swd
        .drive_sequence(&packet[2..2 + bit_count.div_ceil(8)], bit_count);
    response.push(DAP_OK).ok();
}

fn cmd_swd_configure(packet: &[u8], response: &mut DapResponse, ctx: &mut Ctx<'_>) {
    let cfg = packet[1];
    ctx.session.swd_config = cfg;
    super::configure_swd(&mut ctx.wire.adiv5.swd, cfg);
    response.push(DAP_OK).ok();
}

/// Runs each sequence in turn. Info byte: bit 7 set for input (capture), clear for output;
/// bit 6 (input only) leaves the captured bytes out of the response; bits 5:0 the cycle
/// count, 0 meaning 64.
fn cmd_swd_sequence(packet: &[u8], response: &mut DapResponse, ctx: &mut Ctx<'_>) {
    let seq_count = packet[1] as usize;
    let mut in_off = 2usize;

    response.push(DAP_OK).ok();

    for _ in 0..seq_count {
        let info = packet[in_off];
        in_off += 1;

        let cycles = match info & 0x3F {
            0 => 64usize,
            n => n as usize,
        };
        let is_input = (info & 0x80) != 0;
        let no_do = (info & 0x40) != 0;
        let byte_count = cycles.div_ceil(8);

        if is_input {
            let mut tmp = [0u8; 8]; // max 64 cycles = 8 bytes
            ctx.wire
                .adiv5
                .swd
                .capture_sequence(cycles, &mut tmp[..byte_count]);
            if !no_do {
                response.extend_from_slice(&tmp[..byte_count]).ok();
            }
        } else {
            let data = &packet[in_off..in_off + byte_count];
            ctx.wire.adiv5.swd.drive_sequence(data, cycles);
            in_off += byte_count;
        }
    }
}

fn cmd_enter_bootloader(response: &mut DapResponse) -> bool {
    response.push(DAP_OK).ok();
    true
}

/// Answers the port count, the asking interface's port, the interface count, the asking
/// interface and every interface's port (docs/vendor-commands.md).
fn cmd_port_info(response: &mut DapResponse, ctx: &mut Ctx<'_>) {
    let routes = ctx.wire.ports.routes();
    response.push(DAP_OK).ok();
    response.push(crate::config::PORT_COUNT as u8).ok();
    response.push(routes[ctx.interface] as u8).ok();
    response.push(crate::config::INTERFACES as u8).ok();
    response.push(ctx.interface as u8).ok();
    for &port in routes {
        response.push(port as u8).ok();
    }
}

/// `DAP_Vendor2` status: another interface is routed to the port.
#[cfg(multiport)]
const PORT_HELD: u8 = 0x01;

/// Routes the asking interface to a port, refusing one past the last or one another
/// interface holds (docs/vendor-commands.md).
fn cmd_port_select(packet: &[u8], response: &mut DapResponse, ctx: &mut Ctx<'_>) {
    let port = packet[1] as usize;
    #[cfg(multiport)]
    let status = match crate::port::select(ctx.wire, ctx.session, ctx.interface, port) {
        Ok(()) => DAP_OK,
        Err(crate::port::Refused::Held) => PORT_HELD,
        Err(crate::port::Refused::OutOfRange) => DAP_ERROR,
    };
    #[cfg(not(multiport))]
    let status = if port == ctx.wire.ports.route(ctx.interface) {
        DAP_OK
    } else {
        DAP_ERROR
    };
    response.push(status).ok();
}

/// `DAP_Vendor3` response layout. New fields get appended, so this changes only for
/// an incompatible layout.
const STATUS_LAYOUT: u8 = 2;

/// `DAP_Vendor3` feature bits for this build. Bit 0: polling is on at boot.
const FEATURES: u8 = (cfg!(feature = "poll") as u8)
    | (cfg!(spec_current_monitor) as u8) << 1
    | (cfg!(spec_led) as u8) << 2
    | (crate::config::PORT_SWITCHING as u8) << 3
    | (crate::config::MULTI_INTERFACE as u8) << 4
    | (crate::led::HAS_STRIP as u8) << 5;

/// `DAP_Vendor3` target states.
const TARGET_UNKNOWN: u8 = 0;
const TARGET_ABSENT: u8 = 1;
const TARGET_PRESENT: u8 = 2;

/// Answers the build's features and what the poll task last saw on this interface's port,
/// without touching the wire (docs/vendor-commands.md). The target reads unknown during
/// a host session on this interface or with the port's polling off, when the poll task
/// is off the port and what it last saw may be out of date.
fn cmd_status(response: &mut DapResponse, ctx: &Ctx<'_>) {
    let polled = ctx.wire.ports.polled(ctx.wire.port());
    let (target, dpidr) = match ctx.session.target {
        _ if ctx.session.connected || !polled => (TARGET_UNKNOWN, 0),
        super::Target::Unknown => (TARGET_UNKNOWN, 0),
        super::Target::Absent => (TARGET_ABSENT, 0),
        super::Target::Present(dpidr) => (TARGET_PRESENT, dpidr),
    };

    response.push(DAP_OK).ok();
    response.push(STATUS_LAYOUT).ok();
    response.push(FEATURES).ok();
    response.push(target).ok();
    response.extend_from_slice(&dpidr.to_le_bytes()).ok();
}

/// `DAP_Vendor4` monitor states.
const MONITOR_NONE: u8 = 0;
const MONITOR_NOT_ANSWERING: u8 = 1;
const MONITOR_READING: u8 = 2;

/// Answers the current monitor's stored reading, touching neither the wire nor the I²C
/// bus (docs/vendor-commands.md).
fn cmd_current(response: &mut DapResponse) {
    use crate::monitor::{Monitor, Reading};
    let snap = crate::monitor::snapshot();
    let (state, age_ms, r) = match snap.monitor {
        Monitor::None => (MONITOR_NONE, 0, Reading::default()),
        Monitor::NotAnswering => (MONITOR_NOT_ANSWERING, 0, Reading::default()),
        Monitor::Reading { reading, age_ms } => (MONITOR_READING, age_ms, reading),
    };
    response.push(DAP_OK).ok();
    response.push(state).ok();
    response.extend_from_slice(&snap.count.to_le_bytes()).ok();
    response.extend_from_slice(&age_ms.to_le_bytes()).ok();
    for v in [r.bus_voltage_mv, r.current_ma, r.power_mw] {
        response.extend_from_slice(&v.to_le_bytes()).ok();
    }
}

/// `DAP_Vendor5` port byte: every port.
const EVERY_PORT: u8 = 0xFF;

/// Switches polling off or on for one port or all, and answers which ports are polled
/// (docs/vendor-commands.md). Refuses a port past the last or an unknown action,
/// changing nothing.
fn cmd_polling(packet: &[u8], response: &mut DapResponse, ctx: &mut Ctx<'_>) {
    use crate::config::PORT_COUNT;

    let port = packet[1];
    let on = match packet[2] {
        0 => Some(false),
        1 => Some(true),
        2 => None,
        _ => {
            response.push(DAP_ERROR).ok();
            return;
        }
    };
    let ports = if port == EVERY_PORT {
        0..PORT_COUNT
    } else if usize::from(port) < PORT_COUNT {
        usize::from(port)..usize::from(port) + 1
    } else {
        response.push(DAP_ERROR).ok();
        return;
    };
    if let Some(on) = on {
        for p in ports {
            ctx.wire.ports.set_polled(p, on);
        }
    }
    response.push(DAP_OK).ok();
    response
        .extend_from_slice(&ctx.wire.ports.polled_mask().to_le_bytes())
        .ok();
}
