//! CMSIS-DAP command parsing and dispatch: request/response IDs and the handlers
//! that service each supported DAP command.

/// CMSIS-DAP command IDs.  Only the commands this firmware implements are
/// listed; anything else is answered with DAP_ERROR by `dispatch`.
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
    /// Vendor-specific: report the number of target ports and the selected one.
    pub const DAP_VENDOR1: u8 = 0x81;
    /// Vendor-specific: select the target port.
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

/// Status byte of a command that answers one: done.
const DAP_OK: u8 = 0x00;
/// Status byte of a command that answers one: failed, unknown or malformed.
const DAP_ERROR: u8 = 0xFF;
/// `DAP_Transfer`/`DAP_TransferBlock` response bit 3: protocol error (a parity
/// mismatch, or a request this firmware won't run).
const XFER_PROTOCOL_ERROR: u8 = 0x08;
/// `DAP_Transfer`/`DAP_TransferBlock` response: the last transfer ACKed OK.
const XFER_OK: u8 = 0x01;
/// `DAP_Transfer` request bits this firmware doesn't implement: value match (4),
/// match mask (5) and timestamp (7). A request with any of them set ends the command.
const XFER_UNSUPPORTED: u8 = 0x10 | 0x20 | 0x80;

/// Whether `buf` holds a whole request.  The USB loop asks this after every
/// full 64-byte frame: a request that exactly fills its last frame comes with
/// no short frame to end it (probe-rs sends no ZLP), so only its own length
/// says it is complete.
pub fn request_complete(buf: &[u8]) -> bool {
    request_len(buf).is_some_and(|len| len <= buf.len())
}

/// The length of the request at the start of `buf`, or `None` if `buf` ends
/// before the length is known.  A command this firmware doesn't implement
/// counts as whatever has been buffered: it is answered with DAP_ERROR anyway.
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
    pub session: &'a mut super::PortSession,
    pub wire: &'a mut super::Wire,
    pub serial: &'static str,
}

/// Dispatch a CMSIS-DAP command packet (non-empty) to the appropriate handler.
/// Returns `true` if the caller should enter bootloader mode after responding.
///
/// A request shorter than its own length runs nothing: it gets `refuse_short`'s
/// answer. So every handler below can index its request's bytes directly.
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

/// Answer a request cut short with its command's smallest valid response, having
/// run nothing: a status byte of `DAP_ERROR`, or for a command whose answer has no
/// status byte, the answer that says nothing was done (`DAP_SWJ_Pins`: the pins'
/// levels, nothing driven).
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

/// The little-endian `u32` at `packet[at..at + 4]`.
fn le32(packet: &[u8], at: usize) -> u32 {
    u32::from_le_bytes([packet[at], packet[at + 1], packet[at + 2], packet[at + 3]])
}

// --- DAP_Info (0x00) -------------------------------------------------------

fn cmd_info(packet: &[u8], response: &mut DapResponse, ctx: &Ctx<'_>) {
    match packet[1] {
        0x01 => push_str(response, "esp32-swd"),          // vendor
        0x02 => push_str(response, "ESP32-S3 CMSIS-DAP"), // product
        0x03 => push_str(response, ctx.serial),           // serial
        0x04 => push_str(response, "2.1.0"),              // CMSIS-DAP protocol version
        0x09 => push_str(response, env!("CARGO_PKG_VERSION")), // firmware version
        // Capabilities: SWD=1 only (SWO not yet implemented)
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

// --- DAP_HostStatus (0x01) -------------------------------------------------

fn cmd_host_status(response: &mut DapResponse) {
    response.push(DAP_OK).ok();
}

// --- DAP_Connect (0x02) ----------------------------------------------------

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

// --- DAP_Disconnect (0x03) -------------------------------------------------

/// End the session (`PortSession::end`): nRESET released, settings back to defaults.
fn cmd_disconnect(response: &mut DapResponse, ctx: &mut Ctx<'_>) {
    ctx.session.end(&mut ctx.wire.adiv5.swd);
    response.push(DAP_OK).ok();
}

// --- DAP_TransferConfigure (0x04) ------------------------------------------

fn cmd_transfer_configure(packet: &[u8], response: &mut DapResponse, ctx: &mut Ctx<'_>) {
    // Bytes 4-5, the match retry count, are ignored: value match isn't implemented.
    ctx.session.idle_cycles = packet[1];
    ctx.session.wait_retry_count = u16::from_le_bytes([packet[2], packet[3]]);
    response.push(DAP_OK).ok();
}

/// Map an `SwdDriver` transfer error to a CMSIS-DAP transfer response byte.
///
/// Only a read-data parity mismatch (the driver's `0xFF` sentinel) is a protocol
/// error (bit 3).  Any other value is an invalid ACK pattern and is passed through
/// raw, as the reference firmware does: a silent target reads `0b111`, which the
/// host decodes as NO_ACK.  Reporting that as a protocol error instead makes a
/// deselected multidrop DP (e.g. probe-rs sweeping RP2040 TARGETSELs) look like a
/// broken wire.
fn err_resp(e: u8) -> u8 {
    if e == 0xFF {
        XFER_PROTOCOL_ERROR
    } else {
        e & 0x07
    }
}

/// How long a transfer packet may keep retrying WAITs, from when it starts. The
/// watchdog fires after 5 s without the executor running, and one packet runs without
/// an await; at slow clocks, a packet's retry counts alone could take far longer (two
/// transfers' 65535 retries at 100 kHz is about 20 s). From 1 MHz up, a single
/// transfer's retries run out before this does.
const PACKET_WAIT_LIMIT: esp_hal::time::Duration = esp_hal::time::Duration::from_secs(3);

/// When a transfer packet starting now stops retrying WAITs.
fn wait_deadline() -> esp_hal::time::Instant {
    esp_hal::time::Instant::now() + PACKET_WAIT_LIMIT
}

/// SWD read, reissued up to `retries` more times while the target ACKs WAIT, and only
/// until `deadline`: past it, the WAIT stands as the transfer's answer.
///
/// Every read goes through here, including the RDBUFF that collects a posted AP
/// read: a posted access is still running when the AP read ACKs OK, so it is
/// the RDBUFF that sees the WAIT when the bus is stalled (e.g. by a busy flash
/// controller).
fn read_retry(
    swd: &mut super::swd::SwdDriver,
    req: super::swd::Request,
    retries: u16,
    deadline: esp_hal::time::Instant,
) -> Result<(super::swd::Ack, u32), u8> {
    let mut r = swd.read(req);
    for _ in 0..retries {
        if !matches!(r, Ok((super::swd::Ack::Wait, _))) || esp_hal::time::Instant::now() >= deadline
        {
            break;
        }
        r = swd.read(req);
    }
    r
}

/// SWD write, reissued up to `retries` more times while the target ACKs WAIT, and
/// only until `deadline`, as `read_retry`.
fn write_retry(
    swd: &mut super::swd::SwdDriver,
    req: super::swd::Request,
    data: u32,
    retries: u16,
    deadline: esp_hal::time::Instant,
) -> Result<super::swd::Ack, u8> {
    let mut r = swd.write(req, data);
    for _ in 0..retries {
        if !matches!(r, Ok(super::swd::Ack::Wait)) || esp_hal::time::Instant::now() >= deadline {
            break;
        }
        r = swd.write(req, data);
    }
    r
}

// --- DAP_Transfer (0x05) ---------------------------------------------------

/// Run the request's transfers in order, stopping at the first that fails.
///
/// A request that ends in a write ends with an RDBUFF read too, as Arm's reference
/// firmware does: a write ACKs OK once the DP has taken it, before the access
/// completes, so without that read its WAIT or FAULT would show up on some later,
/// unrelated request, or never. That read's ACK becomes the request's status; the
/// count stays the transfers done.
fn cmd_transfer(packet: &[u8], response: &mut DapResponse, ctx: &mut Ctx<'_>) {
    use super::swd::{Ack, Request};

    crate::led::note_transfer(ctx.wire.port());
    let count = packet[2];
    let retry_max = ctx.session.wait_retry_count;
    let deadline = wait_deadline();
    let mut offset = 3usize;
    let mut completed = 0u8;
    let mut last_resp = 0u8;
    // The last transfer that ran was a write.
    let mut check_write = false;

    // Reserve [completed, response]; read data is appended straight after them
    // and both are backfilled before returning.
    let hdr = response.len();
    response.push(0).ok();
    response.push(0).ok();

    'xfers: for _ in 0..count {
        let req_byte = packet[offset];
        offset += 1;

        // Value match, match mask and timestamp aren't implemented. Running such a
        // request as a plain one would be worse than refusing it: a match read's 4
        // match bytes follow it, and a match-mask write would reach the register.
        if req_byte & XFER_UNSUPPORTED != 0 {
            last_resp = XFER_PROTOCOL_ERROR;
            break;
        }

        let apndp = (req_byte & 0x01) != 0;
        let rnw = (req_byte & 0x02) != 0;
        let addr = (req_byte >> 2) & 0x03;
        let req = Request { apndp, rnw, addr };

        if rnw {
            // Stop before a read whose word would not fit in the response.  The
            // host sees `completed < count` and retries the remainder, which is
            // far better than performing the transfer and dropping its data.
            if response.len() + 4 > response.capacity() {
                break;
            }
            match read_retry(&mut ctx.wire.adiv5.swd, req, retry_max, deadline) {
                Ok((Ack::Ok, posted)) => {
                    // AP reads are posted: the data phase holds the previous AP
                    // read's result.  Issue a DP RDBUFF to flush the actual value.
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

/// DP RDBUFF read: collects a posted AP read's value.
const RDBUFF: super::swd::Request = super::swd::Request {
    apndp: false,
    rnw: true,
    addr: 3,
};

// --- DAP_TransferBlock (0x06) ----------------------------------------------
//
// All transfers are to/from a single register.  AP reads use the posted-read
// pipeline: send N+1 SWD transactions (N AP reads + RDBUFF), discard the
// first stale data phase, and return the N actual words.

fn cmd_transfer_block(packet: &[u8], response: &mut DapResponse, ctx: &mut Ctx<'_>) {
    use super::swd::{Ack, Request};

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

    // A read block only ever returns as many words as the response can hold.
    // Clamping up front (rather than dropping words at the end) keeps the posted
    // AP-read pipeline coherent and reports the real count back to the host.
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
            // First transaction: posted AP read, data is stale — discard.
            match swd_read!(req) {
                Ok((Ack::Ok, _)) => {}
                Ok((ack, _)) => finish!(ack as u8),
                Err(e) => finish!(err_resp(e)),
            }
            // Transactions 2..count: each returns the previous word.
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

// --- DAP_WriteAbort (0x08) -------------------------------------------------

/// Write DP ABORT. Answers `DAP_ERROR` if the write isn't ACKed OK; the reference
/// firmware answers OK whatever the ACK, but an error tells the host more.
fn cmd_write_abort(packet: &[u8], response: &mut DapResponse, ctx: &mut Ctx<'_>) {
    // Byte 1: DAP index (ignored for SWD single-drop)
    let abort = le32(packet, 2);
    let ok = ctx
        .wire
        .adiv5
        .dp_write(super::adiv5::dp::ABORT, abort)
        .is_ok();
    response.push(if ok { DAP_OK } else { DAP_ERROR }).ok();
}

// --- DAP_Delay (0x09) ------------------------------------------------------

fn cmd_delay(packet: &[u8], response: &mut DapResponse) {
    let delay_us = u16::from_le_bytes([packet[1], packet[2]]);
    esp_hal::delay::Delay::new().delay_micros(delay_us as u32);
    response.push(DAP_OK).ok();
}

// --- DAP_ResetTarget (0x0A) ------------------------------------------------

/// Pulse nRESET. A port without one does nothing and answers Execute = 0, so the host
/// knows no reset happened (it can still reset the target over SWD).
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

// --- DAP_SWJ_Pins (0x10) ---------------------------------------------------

/// `DAP_SWJ_Pins` bit for nRESET.
const PIN_NRESET: u8 = 0x80;
/// The longest `DAP_SWJ_Pins` wait the spec allows.
const SWJ_PINS_MAX_WAIT_US: u32 = 3_000_000;

/// Drive the selected pins, wait until they read as driven or the wait runs out, and
/// answer every pin's level. Only nRESET is driven: SWCLK and SWDIO stay with SPI2,
/// so selecting them does nothing and doesn't hold up the wait. A port without nRESET
/// ignores it too, so the command then returns at once.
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

/// The `DAP_SWJ_Pins` answer: the levels of the lines of the port on the wire.
fn swj_pins_levels(ctx: &Ctx<'_>) -> u8 {
    ctx.wire
        .adiv5
        .swd
        .pins(&crate::config::PORTS[ctx.wire.port()])
}

// --- DAP_SWJ_Clock (0x11) --------------------------------------------------

/// Set the session's SWD clock: the fastest SPI2 speed at or below the request, within
/// `[swd::MIN_CLOCK_HZ, swd::MAX_CLOCK_HZ]` (`swd::clock_for`). It lasts until the
/// session ends. A request of 0 is refused, as in Arm's reference firmware.
fn cmd_swj_clock(packet: &[u8], response: &mut DapResponse, ctx: &mut Ctx<'_>) {
    let hz = le32(packet, 1);
    if hz == 0 {
        response.push(DAP_ERROR).ok();
        return;
    }
    ctx.session.swd_clock_hz = super::swd::clock_for(hz);
    ctx.wire.adiv5.swd.set_clock(ctx.session.swd_clock_hz);
    response.push(DAP_OK).ok();
}

// --- DAP_SWJ_Sequence (0x12) -----------------------------------------------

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

// --- DAP_SWD_Configure (0x13) ----------------------------------------------

fn cmd_swd_configure(packet: &[u8], response: &mut DapResponse, ctx: &mut Ctx<'_>) {
    // Byte 1: bits[1:0] = turnaround period - 1, bit[2] = always generate a data
    // phase (including after a WAIT/FAULT ACK).
    let cfg = packet[1];
    ctx.session.swd_config = cfg;
    ctx.wire.adiv5.swd.configure(cfg);
    response.push(DAP_OK).ok();
}

// --- DAP_SWD_Sequence (0x1D) -----------------------------------------------
//
// Sequence info byte: bit[7]=1 → input (capture), bit[7]=0 → output (drive)
//                     bit[6] (nDO, input only): if 1, don't include captured
//                     bytes in response.  bits[5:0]: cycle count (0 = 64).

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
        let no_do = (info & 0x40) != 0; // suppress captured bytes in response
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

// --- DAP_Vendor0 (0x80): enter bootloader mode --------------------------------

fn cmd_enter_bootloader(response: &mut DapResponse) -> bool {
    response.push(DAP_OK).ok();
    true
}

// --- DAP_Vendor1 (0x81): port info --------------------------------------------

/// Response: `[0x81, 0x00, port_count, selected]`. `selected` is the port on the wire:
/// the selected one in lines mode, the interface's own in `multiprobe` (the wire is
/// routed to it for every command). A single-port build reports its one port.
fn cmd_port_info(response: &mut DapResponse, ctx: &mut Ctx<'_>) {
    response.push(DAP_OK).ok();
    response.push(crate::config::PORT_COUNT as u8).ok();
    response.push(ctx.wire.port() as u8).ok();
}

// --- DAP_Vendor2 (0x82): port select ------------------------------------------

/// Response: `[0x82, status]`, 0x00 OK or 0xFF for an invalid port. Only lines mode
/// switches ports; elsewhere the one port an interface has is the only valid one.
fn cmd_port_select(packet: &[u8], response: &mut DapResponse, ctx: &mut Ctx<'_>) {
    let port = packet[1] as usize;
    #[cfg(feature = "multiport-lines")]
    let ok = crate::port::select(ctx.wire, ctx.session, port);
    #[cfg(not(feature = "multiport-lines"))]
    let ok = port == ctx.wire.port();
    response.push(if ok { DAP_OK } else { DAP_ERROR }).ok();
}

// --- DAP_Vendor3 (0x83): probe status -----------------------------------------

/// `DAP_Vendor3` response layout. New fields get appended, so this changes only for
/// an incompatible layout.
const STATUS_LAYOUT: u8 = 2;

/// `DAP_Vendor3` feature bits for this build. Bit 0: polling is on at boot.
const FEATURES: u8 = (cfg!(feature = "poll") as u8)
    | (cfg!(feature = "current-monitor") as u8) << 1
    | (cfg!(feature = "neopixel") as u8) << 2
    | (cfg!(feature = "multiport-lines") as u8) << 3
    | (cfg!(feature = "multiprobe") as u8) << 4
    | (crate::led::HAS_STRIP as u8) << 5;

/// `DAP_Vendor3` target states.
const TARGET_UNKNOWN: u8 = 0;
const TARGET_ABSENT: u8 = 1;
const TARGET_PRESENT: u8 = 2;

/// Response: `[0x83, 0x00, layout, features, target, dpidr (LE u32)]`, the target
/// being the one on this interface's port. Never touches the wire. The target reads
/// unknown during a host session on that interface, or with that port's polling off:
/// the poll task is suspended then, so whatever it last saw may be out of date.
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

// --- DAP_Vendor4 (0x84): current monitor reading ------------------------------

/// `DAP_Vendor4` monitor states.
const MONITOR_NONE: u8 = 0;
const MONITOR_NOT_ANSWERING: u8 = 1;
const MONITOR_READING: u8 = 2;

/// Response: `[0x84, 0x00, monitor, count (LE u32), age_ms (LE u32), bus mV, current
/// mA, power mW (LE f32 each)]`, from the stored reading: never touches the wire or
/// the I²C bus. Age and readings are 0 unless the monitor has a reading.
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

// --- DAP_Vendor5 (0x85): polling ----------------------------------------------

/// `DAP_Vendor5` port byte: every port.
const EVERY_PORT: u8 = 0xFF;

/// Request: `[0x85, port, action]`, `port` a port number or `0xFF` for every port,
/// `action` 0 (off), 1 (on) or 2 (report only). Response: `[0x85, 0x00, polled (LE
/// u32)]`, bit *n* set while port *n* is polled, after the change; `[0x85, 0xFF]` for
/// a port past the last or an unknown action, changing nothing. Any interface may
/// switch any port: lines mode has one interface for every port, and in `multiprobe` a
/// port's own interface may be held by a debugger.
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
