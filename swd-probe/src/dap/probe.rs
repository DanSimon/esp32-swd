//! The probe's CMSIS-DAP state: the one shared `Wire` (the SWD driver and the port
//! table's pins, with each interface's route), a `PortSession` per USB interface, and
//! `Probe`, which holds both and runs each command against them.

use swd_client::{Adiv5, SwdDriver};

use super::commands;
use crate::config::INTERFACES;

/// What the poll task last found on a session's port.
#[derive(Clone, Copy)]
pub enum Target {
    /// No poll has finished since boot, the last port move or polling coming on, or
    /// the port's polling is off.
    Unknown,
    /// The last poll got no answer.
    Absent,
    /// The DP answered, with this DPIDR.
    Present(u32),
}

/// The SWD wire, shared by every session: the driver, the port table's pins, each
/// interface's port and which port is on the wire now (always 0 on a single-port build).
pub struct Wire {
    pub adiv5: Adiv5,
    pub ports: crate::port::Ports,
}

impl Wire {
    /// Returns the port on the wire.
    pub fn port(&self) -> usize {
        self.ports.selected()
    }
}

/// WAIT retries per transfer until a host sends `DAP_TransferConfigure`, as in Arm's
/// reference firmware.
const DEFAULT_WAIT_RETRIES: u16 = 100;
/// `DAP_SWD_Configure` until a host sends one: a 1-cycle turnaround, no data phase
/// after WAIT or FAULT.
const DEFAULT_SWD_CONFIG: u8 = 0;

/// One host's CMSIS-DAP state, kept per USB interface so one host's settings and
/// `DAP_Connect` don't leak into another's.
pub struct PortSession {
    /// Between `DAP_Connect` and `DAP_Disconnect`; the poll task stays off the port.
    pub connected: bool,
    pub wait_retry_count: u16,
    pub idle_cycles: u8,
    /// The last `DAP_SWD_Configure` byte, applied to the driver before every command.
    pub swd_config: u8,
    /// The SWD clock from the last `DAP_SWJ_Clock` (as `swd_client::clock_for` resolved it),
    /// applied to the driver before every command.
    pub swd_clock_hz: u32,
    pub target: Target,
}

impl PortSession {
    const fn new() -> Self {
        Self {
            connected: false,
            wait_retry_count: DEFAULT_WAIT_RETRIES,
            idle_cycles: 0,
            swd_config: DEFAULT_SWD_CONFIG,
            swd_clock_hz: crate::config::SWD_DEFAULT_FREQ_HZ,
            target: Target::Unknown,
        }
    }

    /// Ends the host's session, with `swd` routed to its port, so neither a held reset nor
    /// a setting outlives the host: releases nRESET and restores the defaults. Keeps the
    /// poll task's view of the target.
    pub fn end(&mut self, swd: &mut SwdDriver) {
        swd.reset_deassert();
        self.connected = false;
        self.wait_retry_count = DEFAULT_WAIT_RETRIES;
        self.idle_cycles = 0;
        self.swd_config = DEFAULT_SWD_CONFIG;
        configure_swd(swd, DEFAULT_SWD_CONFIG);
        self.swd_clock_hz = crate::config::SWD_DEFAULT_FREQ_HZ;
        swd.set_clock(self.swd_clock_hz);
    }
}

/// Applies a `DAP_SWD_Configure` byte to `swd`: `bits[1:0]` = turnaround period - 1,
/// `bit[2]` = always generate a data phase, even after WAIT or FAULT.
pub fn configure_swd(swd: &mut SwdDriver, cfg: u8) {
    swd.configure((cfg & 0x03) + 1, cfg & 0x04 != 0);
}

/// The whole probe: the wire, every session, and the serial `DAP_Info` reports.
pub struct Probe {
    pub wire: Wire,
    pub sessions: [PortSession; INTERFACES],
    pub serial: &'static str,
}

impl Probe {
    /// Wraps `swd`, built on no pads, and connects it to port 0.
    pub fn new(mut swd: SwdDriver, serial: &'static str) -> Self {
        let ports = crate::port::Ports::new(&mut swd);
        Self {
            wire: Wire {
                adiv5: Adiv5::new(swd),
                ports,
            },
            sessions: [const { PortSession::new() }; INTERFACES],
            serial,
        }
    }

    /// Returns the port session `i` talks to: its interface's route.
    pub fn session_port(&self, i: usize) -> usize {
        self.wire.ports.route(i)
    }

    /// Returns session `i` and the wire set up for it: on interface `i`'s port, with the
    /// session's `DAP_SWD_Configure` settings and clock applied.
    pub fn bind(&mut self, i: usize) -> (&mut PortSession, &mut Wire) {
        let session = &mut self.sessions[i];
        let wire = &mut self.wire;
        #[cfg(multiport)]
        if crate::config::MULTI_INTERFACE {
            crate::port::route(wire, wire.ports.route(i));
        }
        configure_swd(&mut wire.adiv5.swd, session.swd_config);
        wire.adiv5.swd.set_clock(session.swd_clock_hz);
        (session, wire)
    }

    /// Ends session `i` (`PortSession::end`) once its interface's endpoints are disabled.
    pub fn end_session(&mut self, i: usize) {
        let (session, wire) = self.bind(i);
        session.end(&mut wire.adiv5.swd);
    }

    /// Runs one request from session `i`. Returns `true` if the caller should enter
    /// bootloader mode after sending the response.
    pub fn process(
        &mut self,
        i: usize,
        packet: &[u8],
        response: &mut commands::DapResponse,
    ) -> bool {
        if packet.is_empty() {
            return false;
        }
        let serial = self.serial;
        let (session, wire) = self.bind(i);
        let mut ctx = commands::Ctx {
            interface: i,
            session,
            wire,
            serial,
        };
        commands::dispatch(packet, response, &mut ctx)
    }
}
