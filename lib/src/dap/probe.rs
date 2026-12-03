//! The probe's CMSIS-DAP state: the one shared `Wire` (the SWD driver and the port
//! table's pins, with which port it's routed to), a `PortSession` per USB interface,
//! and `Probe`, which holds both and runs each command against them.

use super::adiv5::Adiv5;
use super::commands;
use super::swd::SwdDriver;

/// Host sessions, one per USB interface: one per port in `multiprobe`, else one.
#[cfg(feature = "multiprobe")]
pub const SESSIONS: usize = crate::config::PORT_COUNT;
/// Host sessions, one per USB interface: one per port in `multiprobe`, else one.
#[cfg(not(feature = "multiprobe"))]
pub const SESSIONS: usize = 1;

/// What the poll task last found on a session's port.
#[derive(Clone, Copy)]
pub enum Target {
    /// No poll has finished since boot, the last port switch or polling coming on, or
    /// the port's polling is off.
    Unknown,
    /// The last poll got no answer.
    Absent,
    /// The DP answered, with this DPIDR.
    Present(u32),
}

/// The SWD wire, shared by every session: the driver, the port table's pins and which
/// port is on the wire now (always 0 on a single-port build).
pub struct Wire {
    pub adiv5: Adiv5,
    pub ports: crate::port::Ports,
}

impl Wire {
    /// The port on the wire now.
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
    /// The SWD clock from the last `DAP_SWJ_Clock` (as `swd::clock_for` resolved it),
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

    /// End the host's session, with `swd` routed to its port: release nRESET, mark it
    /// closed and put its settings back to their defaults, so neither a held reset nor
    /// a setting outlives the host. The poll task's view of the target is kept.
    pub fn end(&mut self, swd: &mut SwdDriver) {
        swd.reset_deassert();
        self.connected = false;
        self.wait_retry_count = DEFAULT_WAIT_RETRIES;
        self.idle_cycles = 0;
        self.swd_config = DEFAULT_SWD_CONFIG;
        swd.configure(DEFAULT_SWD_CONFIG);
        self.swd_clock_hz = crate::config::SWD_DEFAULT_FREQ_HZ;
        swd.set_clock(self.swd_clock_hz);
    }
}

/// The whole probe: the wire, every session, and the serial `DAP_Info` reports.
pub struct Probe {
    pub wire: Wire,
    pub sessions: [PortSession; SESSIONS],
    pub serial: &'static str,
}

impl Probe {
    /// Wrap `swd`, built on no pads, and connect it to port 0.
    pub fn new(mut swd: SwdDriver, serial: &'static str) -> Self {
        let ports = crate::port::Ports::new(&mut swd);
        Self {
            wire: Wire {
                adiv5: Adiv5::new(swd),
                ports,
            },
            sessions: [const { PortSession::new() }; SESSIONS],
            serial,
        }
    }

    /// The port session `i` talks to: its own in `multiprobe`, else whichever is on the
    /// wire.
    pub fn session_port(&self, i: usize) -> usize {
        #[cfg(feature = "multiprobe")]
        return i;
        #[cfg(not(feature = "multiprobe"))]
        {
            let _ = i;
            self.wire.port()
        }
    }

    /// Session `i` and the wire, set up for it: in `multiprobe` the wire is routed to
    /// port `i`, and the driver gets the session's `DAP_SWD_Configure` settings and
    /// clock.
    pub fn bind(&mut self, i: usize) -> (&mut PortSession, &mut Wire) {
        let session = &mut self.sessions[i];
        let wire = &mut self.wire;
        #[cfg(feature = "multiprobe")]
        crate::port::route(wire, i);
        wire.adiv5.swd.configure(session.swd_config);
        wire.adiv5.swd.set_clock(session.swd_clock_hz);
        (session, wire)
    }

    /// End session `i` (`PortSession::end`), when its host has gone: its interface's
    /// endpoints were disabled.
    pub fn end_session(&mut self, i: usize) {
        let (session, wire) = self.bind(i);
        session.end(&mut wire.adiv5.swd);
    }

    /// Run one request from session `i`. Returns `true` if the caller should enter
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
            session,
            wire,
            serial,
        };
        commands::dispatch(packet, response, &mut ctx)
    }
}
